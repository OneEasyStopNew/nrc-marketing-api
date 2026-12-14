# Connecting X accounts (NRC-71) against real Postgres/RLS and the simulated X API
# (tests/fake_x.py). Nothing here calls the real X API.

import base64
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.x_deps import get_optional_x_api, get_optional_x_config
from app.core.crypto import TokenCipher
from app.core.errors import AccountNotPublishableError, NotFoundError
from app.db.session import bind_tenant
from app.models import ChannelAccount, Membership, MembershipStudy, XConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_capabilities.x import RECORD
from app.services.x_accounts import (
    WAITING_FOR_PLATFORM_ACCESS,
    XConfig,
    load_publish_target,
    mark_access_lost,
)
from app.services.x_api import HttpXApi
from tests.conftest import AuthHeaders, World, app_session, owner_session
from tests.fake_x import ALL_SCOPES, BASE, CLIENT_ID, CLIENT_SECRET, USER_ID, USERNAME, FakeX
from tests.social_world import Api as SocialApi

API = "/v1/marketing"
KEY = "k1:" + base64.b64encode(b"7" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/x/oauth/callback"
REDIRECT = f"https://api.example.org{CALLBACK}"


def _config(mode: str = "test_only", test_users: frozenset[str] = frozenset({USER_ID})) -> XConfig:
    # The fake X's account is the listed test account unless test_users says otherwise.
    return XConfig(
        client_id=CLIENT_ID,
        redirect_uri=REDIRECT,
        authorize_url="https://x.com/i/oauth2/authorize",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode=mode,
        cipher=TokenCipher(SecretStr(KEY)),
        test_user_ids=test_users,
    )


@pytest.fixture
def fake() -> FakeX:
    return FakeX()


@pytest.fixture
async def x_api(fake: FakeX) -> AsyncIterator[HttpXApi]:
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        yield HttpXApi(
            http, api_base_url=BASE, client_id=CLIENT_ID, client_secret=SecretStr(CLIENT_SECRET)
        )


@pytest.fixture
def config() -> list[XConfig | None]:
    # A box, so a test can change the mode (or unset X) after the client is built.
    return [_config()]


@pytest.fixture
def app_overrides(
    x_api: HttpXApi, config: list[XConfig | None]
) -> dict[Callable[..., object], Callable[..., object]]:
    # The optional ones feed the connect routes and the shared disconnect hook alike.
    return {
        get_optional_x_api: lambda: x_api,
        get_optional_x_config: lambda: config[0],
    }


@pytest.fixture(autouse=True)
async def admins(connection: AsyncConnection, world: World) -> None:
    for tenant, subs in (
        (world.a.tenant_id, ("admin-a", "admin-a2")),
        (world.b.tenant_id, ("admin-b",)),
    ):
        async with owner_session(connection, tenant) as db:
            db.add_all(Membership(tenant_id=tenant, user_sub=sub, roles=["admin"]) for sub in subs)


async def _start(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    fake: FakeX | None = None,
    sub: str = "admin-a",
) -> tuple[str, str]:
    response = await client.post(
        f"{API}/integrations/x/connect",
        headers=auth(sub, tenant),
        json={"return_path": "/accounts"},
    )
    assert response.status_code == 201, response.text
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    if fake is not None:
        fake.expected_challenge = query["code_challenge"][0]
    return response.json()["connection_id"], query["state"][0]


async def _callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    assert response.headers["cache-control"] == "no-store"
    return parse_qs(urlsplit(location).query)


async def _connect(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, fake: FakeX
) -> httpx.Response:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    await _callback(client, state=state, code="good-code")
    return await client.post(
        f"{API}/integrations/x/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
        json={"x_user_id": USER_ID},
    )


async def _account_row(
    connection: AsyncConnection, tenant: UUID, account_id: str
) -> ChannelAccount:
    async with app_session(connection) as db:
        await bind_tenant(db, tenant)
        row = await db.get(ChannelAccount, UUID(account_id))
        assert row is not None
        return row


def _stored_token(row: ChannelAccount) -> str:
    assert row.token_encrypted is not None
    context = f"channel-account:{row.tenant_id}:{row.id}"
    return TokenCipher(SecretStr(KEY)).decrypt(row.token_encrypted, context=context)


async def test_an_admin_connects_an_x_account_without_exposing_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    landing = await _callback(client, state=state, code="good-code")
    found = await client.get(
        f"{API}/integrations/x/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    bound = await client.post(
        f"{API}/integrations/x/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
        json={"x_user_id": USER_ID},
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert landing == {"x_connection": [connection_id], "x_connect": ["confirm_account"]}
    assert found.json()["profile"] == {
        "x_user_id": USER_ID,
        "username": USERNAME,
        "name": "Synthetic Clinic",
        "can_publish": True,
        "missing_permissions": [],
        "already_connected": False,
    }
    assert bound.status_code == 200, bound.text
    account = bound.json()
    assert (account["channel"], account["handle"], account["state"]) == ("x", USERNAME, "TEST_ONLY")
    assert account["permissions"] == sorted(RECORD.scopes)
    assert account["capabilities"]["version"] == RECORD.version
    # NRC-31: X waits for platform access, except a listed test account in test_only (staging),
    # which the fake X's account is; the flow publishes to it (NRC-34/36/71 wiring).
    assert account["connection_state"] == "test_only"
    assert account["publishing_available"] is True
    assert [a["id"] for a in listed.json()["items"]] == [account["id"]]
    secrets_seen = [*fake.access_tokens, *fake.refresh_tokens, *fake.revoked, CLIENT_SECRET]
    for body in (found.text, bound.text, listed.text, caplog.text):
        assert not any(secret in body for secret in secrets_seen)

    row = await _account_row(connection, world.a.tenant_id, account["id"])
    assert row.token_encrypted is not None
    # The stored token is the live (rotated) refresh token, and only encrypted.
    stored = _stored_token(row)
    assert stored in fake.refresh_tokens
    assert stored not in row.token_encrypted
    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        session = await db.get(XConnectSession, UUID(connection_id))
    assert session is not None
    assert session.refresh_token_encrypted is None  # gone once bound
    assert state.split(".", 1)[1] not in session.state_hash


async def test_the_login_url_uses_pkce_s256_and_the_publishing_scopes(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        f"{API}/integrations/x/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )
    url = urlsplit(response.json()["authorization_url"])
    query = parse_qs(url.query)

    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://x.com/i/oauth2/authorize"
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT]
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["tweet.read tweet.write users.read media.write offline.access"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert query["state"][0].startswith(f"{world.a.tenant_id.hex}.")


async def test_a_code_without_the_matching_pkce_verifier_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeX
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    fake.expected_challenge = "another-login-s-challenge"

    landing = await _callback(client, state=state, code="good-code")
    after = await client.get(
        f"{API}/integrations/x/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing["x_connect"] == ["failed"]
    assert (after.json()["status"], after.json()["error_code"]) == ("FAILED", "x_error")


@pytest.mark.parametrize(
    "forge",
    [
        lambda s: s,  # replayed
        lambda s: s.split(".")[0] + ".not-the-secret",
        lambda s: uuid4().hex + "." + s.split(".")[1],  # right secret, another tenant
        lambda s: "garbage",
        lambda s: "",
    ],
    ids=["replay", "wrong-secret", "other-tenant", "malformed", "empty"],
)
async def test_a_replayed_or_forged_state_is_refused_and_changes_nothing(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    forge: Callable[[str], str],
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    await _callback(client, state=state, code="good-code")
    calls = len(fake.calls)

    landing = await _callback(client, state=forge(state), code="good-code")
    after = await client.get(
        f"{API}/integrations/x/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing == {"x_connect": ["failed"], "reason": ["invalid_state"]}
    assert len(fake.calls) == calls  # X was never called
    assert after.json()["status"] == "AWAITING_SELECTION"


async def test_cancelled_expired_and_tokenless_logins_land_with_a_reason(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    cancelled_id, cancelled = await _start(client, auth, world.a.tenant_id)
    expired_id, expired = await _start(client, auth, world.a.tenant_id)
    no_refresh_id, no_refresh = await _start(client, auth, world.a.tenant_id)
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            update(XConnectSession)
            .where(XConnectSession.id == UUID(expired_id))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )

    results = [
        await _callback(client, state=cancelled, error="access_denied"),
        await _callback(client, state=expired, code="good-code"),
    ]
    fake.granted = ALL_SCOPES - {"offline.access"}
    results.append(await _callback(client, state=no_refresh, code="good-code"))
    reasons = [
        (
            await client.get(
                f"{API}/integrations/x/connections/{cid}",
                headers=auth("admin-a", world.a.tenant_id),
            )
        ).json()["error_code"]
        for cid in (cancelled_id, expired_id, no_refresh_id)
    ]

    assert [r["x_connect"] for r in results] == [["failed"]] * 3
    assert reasons == ["login_cancelled", "state_expired", "no_refresh_token"]


async def test_only_the_admin_who_started_the_login_can_see_or_confirm_it(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeX
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/x/connections/{connection_id}"
    body = {"x_user_id": USER_ID}

    other_admin = await client.get(url, headers=auth("admin-a2", world.a.tenant_id))
    other_tenant = await client.post(
        f"{url}/confirm", headers=auth("admin-b", world.b.tenant_id), json=body
    )
    creator = await client.post(
        f"{url}/confirm", headers=auth("creator-a", world.a.tenant_id), json=body
    )
    anonymous = await client.post(f"{url}/confirm", json=body)

    assert other_admin.status_code == 404
    assert other_tenant.status_code == 404
    assert creator.status_code == 403
    assert anonymous.status_code == 401


async def test_only_the_account_the_login_returned_can_be_bound_and_only_once(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeX
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/x/connections/{connection_id}/confirm"
    headers = auth("admin-a", world.a.tenant_id)

    other = await client.post(url, headers=headers, json={"x_user_id": "42"})
    first = await client.post(url, headers=headers, json={"x_user_id": USER_ID})
    again = await client.post(url, headers=headers, json={"x_user_id": USER_ID})

    assert other.status_code == 409
    assert first.status_code == 200, first.text
    assert again.status_code == 409


async def test_a_confirm_that_x_interrupts_can_be_retried(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeX
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id, fake)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/x/connections/{connection_id}/confirm"
    headers = auth("admin-a", world.a.tenant_id)
    fake.fail("me", httpx.ConnectError("down"))

    interrupted = await client.post(url, headers=headers, json={"x_user_id": USER_ID})
    retried = await client.post(url, headers=headers, json={"x_user_id": USER_ID})

    # The refresh token X rotated during the first try was kept, so the retry works.
    assert interrupted.status_code == 503
    assert retried.status_code == 200, retried.text


@pytest.mark.parametrize(
    ("mode", "test_users", "state", "reason", "shown"),
    [
        pytest.param(
            "waiting",
            {USER_ID},
            "PENDING_APP_REVIEW",
            "Waiting for platform access",
            "waiting_for_platform_approval",
            id="waiting",
        ),
        pytest.param(
            "test_only", {USER_ID}, "TEST_ONLY", "test X account", "test_only", id="test-account"
        ),
        pytest.param(
            "test_only",
            {"42"},
            "PENDING_APP_REVIEW",
            "not one of them",
            "waiting_for_platform_approval",
            id="not-a-test-account",
        ),
        # live is not enabled in this release: it waits like production.
        pytest.param(
            "live",
            {USER_ID},
            "PENDING_APP_REVIEW",
            "Waiting for platform access",
            "waiting_for_platform_approval",
            id="live-still-waits",
        ),
    ],
)
async def test_the_access_mode_decides_the_account_state(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    config: list[XConfig | None],
    mode: str,
    test_users: set[str],
    state: str,
    reason: str,
    shown: str,
) -> None:
    config[0] = _config(mode, frozenset(test_users))

    account = (await _connect(client, auth, world, fake)).json()

    assert account["state"] == state
    assert reason in account["state_reason"]
    assert account["connection_state"] == shown
    # The flow sends to X (NRC-34/36/71 wiring), so only a listed test account shows ready.
    assert account["publishing_available"] is (shown == "test_only")


async def test_a_declined_permission_blocks_publishing_with_a_reason(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeX
) -> None:
    fake.granted = ALL_SCOPES - {"media.write"}

    account = (await _connect(client, auth, world, fake)).json()

    assert account["state"] == "PERMISSION_MISSING"
    assert account["connection_state"] == "scope_missing"
    assert "media.write" in account["state_reason"]


async def test_reconnect_refreshes_the_same_account_only_for_the_same_x_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    headers = auth("admin-a", world.a.tenant_id)
    old = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))

    started = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/reconnect", headers=headers, json={}
    )
    query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
    state, fake.expected_challenge = query["state"][0], query["code_challenge"][0]
    same = await _callback(client, state=state, code="good-code")
    new = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))

    started = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/reconnect", headers=headers, json={}
    )
    query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
    state, fake.expected_challenge = query["state"][0], query["code_challenge"][0]
    fake.user_id = "1700000000000000999"
    other = await _callback(client, state=state, code="good-code")

    assert same["x_connect"] == ["reconnected"]
    assert new != old
    assert other["x_connect"] == ["failed"]
    assert _stored_token(await _account_row(connection, world.a.tenant_id, account_id)) == new


async def test_x_endpoints_do_not_reach_other_channels_or_tenants(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    facebook = uuid4()
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(
            ChannelAccount(
                id=facebook,
                tenant_id=world.a.tenant_id,
                channel=AccountChannel.FACEBOOK,
                provider_account_id="1001",
                page_id="1001",
                name="Synthetic Page",
                state=AccountState.CONNECTED,
                capability_version="meta-v26.0-2026-11-25",
                connected_by="admin-a",
                connected_at=datetime.now(UTC),
            )
        )

    other_tenant = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/check",
        headers=auth("admin-b", world.b.tenant_id),
    )
    other_tenant_reconnect = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/reconnect",
        headers=auth("admin-b", world.b.tenant_id),
        json={},
    )
    not_x = await client.post(
        f"{API}/integrations/x/accounts/{facebook}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed_b = await client.get(
        f"{API}/channel-accounts", headers=auth("admin-b", world.b.tenant_id)
    )

    assert other_tenant.status_code == 404
    assert other_tenant_reconnect.status_code == 404
    assert not_x.status_code == 404
    assert listed_b.json()["items"] == []


async def test_check_refreshes_and_rotates_the_stored_token(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    before = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))

    checked = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    after = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))
    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == "TEST_ONLY"
    assert after != before
    assert before not in fake.refresh_tokens  # X ended the old one
    assert after in fake.refresh_tokens


async def test_check_marks_the_account_revoked_when_x_refuses_the_token(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    fake.refresh_tokens.clear()  # the owner removed the app in X settings

    checked = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert (checked.json()["state"], checked.json()["connection_state"]) == ("REVOKED", "revoked")


async def test_check_does_not_change_the_account_when_x_is_down(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    before = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))
    fake.fail("token", httpx.ConnectError("down"))

    checked = await client.post(
        f"{API}/integrations/x/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    row = await _account_row(connection, world.a.tenant_id, account_id)
    assert checked.status_code == 503
    assert row.state is AccountState.TEST_ONLY
    assert _stored_token(row) == before


async def test_disconnect_revokes_the_x_token_and_forgets_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    stored = _stored_token(await _account_row(connection, world.a.tenant_id, account_id))

    first = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )

    row = await _account_row(connection, world.a.tenant_id, account_id)
    assert first.json()["state"] == "DISCONNECTED"
    assert row.token_encrypted is None
    assert fake.revoked == [stored]
    assert stored not in fake.refresh_tokens


async def test_disconnect_still_forgets_the_token_when_x_does_not_answer(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = (await _connect(client, auth, world, fake)).json()["id"]
    fake.fail("revoke", httpx.ReadTimeout("lost"))

    response = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )

    row = await _account_row(connection, world.a.tenant_id, account_id)
    assert response.json()["state"] == "DISCONNECTED"
    assert row.token_encrypted is None


async def test_connecting_answers_501_while_waiting_for_platform_access(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, config: list[XConfig | None]
) -> None:
    config[0] = None

    started = await client.post(
        f"{API}/integrations/x/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )
    capabilities = await client.get(
        f"{API}/channel-capabilities", headers=auth("admin-a", world.a.tenant_id)
    )

    assert started.status_code == 501
    assert "waiting for platform access" in started.json()["message"]
    x = next(item for item in capabilities.json()["items"] if item["network"] == "x")
    assert x["status"] == "waiting_for_platform_approval"
    assert x["publishing_available"] is False
    assert x["status_reason"].startswith("Waiting for platform access")


@pytest.mark.parametrize("path", ["https://evil.example/x", "//evil.example", "/ok?x=1"])
async def test_the_return_path_cannot_point_off_the_web_app(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, path: str
) -> None:
    response = await client.post(
        f"{API}/integrations/x/connect",
        headers=auth("admin-a", world.a.tenant_id),
        json={"return_path": path},
    )

    assert response.status_code == 422


async def test_x_sessions_are_isolated_per_tenant(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _start(client, auth, world.a.tenant_id)

    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        rows = list(await db.scalars(select(XConnectSession)))

    assert rows == []


async def test_the_sessions_table_is_tenant_isolated_with_least_privilege(
    connection: AsyncConnection,
) -> None:
    rls = (
        await connection.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                " WHERE relname = 'x_connect_sessions'"
            )
        )
    ).one()
    grants = await connection.execute(
        text(
            "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'x_connect_sessions'"
            " AND grantee IN ('marketing_app', 'marketing_worker')"
        )
    )

    assert (rls.relrowsecurity, rls.relforcerowsecurity) == (True, True)
    assert {(row.grantee, row.privilege_type) for row in grants} == {
        ("marketing_app", "SELECT"),
        ("marketing_app", "INSERT"),
        ("marketing_app", "UPDATE"),
    }


# ---- publishing is refused while X waits for platform access


@pytest.mark.parametrize(
    ("mode", "test_users", "content_type", "allowed", "shown"),
    [
        pytest.param(
            "waiting", {USER_ID}, "text", False, "waiting_for_platform_approval", id="waiting"
        ),
        pytest.param("live", {USER_ID}, "text", False, "waiting_for_platform_approval", id="live"),
        pytest.param(
            "test_only", {"42"}, "text", False, "waiting_for_platform_approval", id="not-a-tester"
        ),
        pytest.param("test_only", {USER_ID}, "text", True, None, id="tester-text"),
        pytest.param("test_only", {USER_ID}, "image", True, None, id="tester-image"),
    ],
)
async def test_publish_checks_let_only_a_test_account_publish_to_x(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    config: list[XConfig | None],
    mode: str,
    test_users: set[str],
    content_type: str,
    allowed: bool,
    shown: str | None,
) -> None:
    # Production waits (waiting, and live until it is enabled); staging test_only lets only the
    # listed test accounts through, for text and text with one image.
    config[0] = _config(mode, frozenset(test_users))
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="publisher-a", roles=["publisher"]))
        await db.flush()
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="publisher-a", study_id=world.a.study_id
            )
        )
    api = SocialApi(client, auth, world.a.tenant_id)
    await api.team("Synthetic X", [account_id], ["publisher-a"], "publish")

    response = await client.post(
        f"{API}/publish-checks",
        headers=api.headers("publisher-a"),
        json={
            "account_id": str(account_id),
            "content_type": content_type,
            "study_id": str(world.a.study_id),
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["allowed"] is allowed, body
    if not allowed:
        assert body["reason"] == "ACCOUNT_NOT_PUBLISHABLE"
        assert body["details"]["connection_state"] == shown


async def test_the_publish_target_refuses_x_unless_it_is_a_listed_test_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    x_api: HttpXApi,
) -> None:
    # Checked again right before a send: a mode or test-list change since connecting wins.
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])
    for changed in (_config("waiting"), _config("live"), _config("test_only", frozenset({"42"}))):
        async with app_session(connection) as db:
            await bind_tenant(db, world.a.tenant_id)
            with pytest.raises(AccountNotPublishableError) as refused:
                await load_publish_target(db, world.a.tenant_id, account_id, changed, x_api)
        assert refused.value.details is not None
        assert refused.value.details["reason"] == "waiting_for_platform_access"


# ---- the pre-dispatch check the NRC-14 worker calls


async def test_the_publish_target_carries_a_fresh_access_token(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    x_api: HttpXApi,
) -> None:
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await load_publish_target(db, world.a.tenant_id, account_id, _config(), x_api)

    row = await _account_row(connection, world.a.tenant_id, str(account_id))
    assert target.x_user_id == USER_ID
    assert target.access_token.get_secret_value() in fake.access_tokens
    assert target.access_token.get_secret_value() not in repr(target)
    # The rotated refresh token was stored before the access token was handed out.
    assert _stored_token(row) in fake.refresh_tokens


async def test_the_publish_target_refuses_another_tenants_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    x_api: HttpXApi,
) -> None:
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])

    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        with pytest.raises(NotFoundError, match="X account not found"):
            await load_publish_target(db, world.b.tenant_id, account_id, _config(), x_api)


@pytest.mark.parametrize(
    ("values", "mode", "reason"),
    [
        ({"state": AccountState.PENDING_APP_REVIEW}, "test_only", WAITING_FOR_PLATFORM_ACCESS),
        ({}, "waiting", WAITING_FOR_PLATFORM_ACCESS),
        ({"state": AccountState.REVOKED}, "test_only", "REVOKED"),
        ({"state": AccountState.DISCONNECTED}, "test_only", "DISCONNECTED"),
        ({"granted_scopes": ["tweet.read"]}, "test_only", "permission_missing"),
        ({"token_encrypted": "v1:k1:AAAA"}, "test_only", "access_revoked"),
    ],
    ids=["waiting-state", "waiting-mode", "revoked", "disconnected", "scope", "unreadable"],
)
async def test_the_publish_target_refuses_an_account_that_cannot_publish_now(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    x_api: HttpXApi,
    values: dict[str, object],
    mode: str,
    reason: str,
) -> None:
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])
    if values:
        async with owner_session(connection, world.a.tenant_id) as db:
            await db.execute(
                update(ChannelAccount).where(ChannelAccount.id == account_id).values(**values)
            )

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, _config(mode), x_api)

    assert refused.value.details is not None
    assert refused.value.details["reason"] == reason


async def test_the_publish_target_marks_the_account_revoked_when_x_refuses_the_token(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
    x_api: HttpXApi,
) -> None:
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])
    fake.refresh_tokens.clear()

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError):
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), x_api)

    row = await _account_row(connection, world.a.tenant_id, str(account_id))
    assert row.state is AccountState.REVOKED


async def test_a_token_refused_during_a_send_marks_the_account_revoked(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeX,
) -> None:
    account_id = UUID((await _connect(client, auth, world, fake)).json()["id"])

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        await mark_access_lost(db, world.a.tenant_id, account_id)
        await db.commit()

    row = await _account_row(connection, world.a.tenant_id, str(account_id))
    assert row.state is AccountState.REVOKED
