# Connecting Threads profiles (NRC-34) against real Postgres/RLS and the simulated Threads API
# (tests/fake_threads.py). Nothing here calls the real Threads API.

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

from app.api.routes.channel_accounts import get_meta_config
from app.api.routes.threads import get_threads_api, get_threads_config
from app.core.crypto import TokenCipher
from app.core.errors import AccountNotPublishableError, NotFoundError
from app.db.session import bind_tenant
from app.models import ChannelAccount, Membership, MembershipStudy, ThreadsConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_accounts import MetaConfig
from app.services.channel_capabilities.threads import RECORD
from app.services.threads_accounts import (
    ThreadsConfig,
    load_publish_target,
    mark_access_lost,
    require_threads_config,
)
from app.services.threads_api import HttpThreadsApi, ThreadsApiError
from tests.conftest import AuthHeaders, World, app_session, owner_session
from tests.fake_threads import (
    APP_ID,
    APP_SECRET,
    BASE,
    LONG_TOKEN,
    REFRESHED_TOKEN,
    SHORT_TOKEN,
    USER_ID,
    FakeThreads,
)
from tests.social_world import Api as SocialApi
from tests.social_world import limits

API = "/v1/marketing"
KEY = "k1:" + base64.b64encode(b"7" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/threads/oauth/callback"
REDIRECT = f"https://api.example.org{CALLBACK}"


def _config(mode: str = "development") -> ThreadsConfig:
    return ThreadsConfig(
        app_id=APP_ID,
        redirect_uri=REDIRECT,
        authorize_url="https://threads.com/oauth/authorize",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode=mode,
        cipher=TokenCipher(SecretStr(KEY)),
    )


def meta_config() -> MetaConfig:
    # Meta configured too, so its check and reconnect endpoints reach their channel guard.
    return MetaConfig(
        app_id="123456789",
        redirect_uri="https://api.example.org/webhooks/meta/oauth/callback",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode="development",
        cipher=TokenCipher(SecretStr(KEY)),
    )


@pytest.fixture
def fake() -> FakeThreads:
    return FakeThreads()


@pytest.fixture
async def threads_api(fake: FakeThreads) -> AsyncIterator[HttpThreadsApi]:
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        yield HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )


@pytest.fixture
def config() -> list[ThreadsConfig | None]:
    # A box, so a test can change the mode (or unset Threads) after the client is built.
    return [_config()]


@pytest.fixture
def app_overrides(
    threads_api: HttpThreadsApi, config: list[ThreadsConfig | None]
) -> dict[Callable[..., object], Callable[..., object]]:
    return {
        get_threads_api: lambda: threads_api,
        get_threads_config: lambda: require_threads_config(config[0]),
        get_meta_config: meta_config,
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
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> tuple[str, str]:
    response = await client.post(
        f"{API}/integrations/threads/connect",
        headers=auth(sub, tenant),
        json={"return_path": "/accounts"},
    )
    assert response.status_code == 201, response.text
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    return response.json()["connection_id"], query["state"][0]


async def _callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    assert response.headers["cache-control"] == "no-store"
    return parse_qs(urlsplit(location).query)


async def _connect(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, user_id: str = USER_ID
) -> httpx.Response:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    return await client.post(
        f"{API}/integrations/threads/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
        json={"threads_user_id": user_id},
    )


async def _account_row(
    connection: AsyncConnection, tenant: UUID, account_id: str
) -> ChannelAccount:
    async with app_session(connection) as db:
        await bind_tenant(db, tenant)
        row = await db.get(ChannelAccount, UUID(account_id))
        assert row is not None
        return row


async def test_an_admin_connects_a_threads_profile_without_exposing_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    landing = await _callback(client, state=state, code="good-code")
    found = await client.get(
        f"{API}/integrations/threads/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    bound = await client.post(
        f"{API}/integrations/threads/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
        json={"threads_user_id": USER_ID},
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert landing == {
        "threads_connection": [connection_id],
        "threads_connect": ["confirm_account"],
    }
    assert found.json()["profile"] == {
        "threads_user_id": USER_ID,
        "username": "synthetic.clinic",
        "name": "Synthetic Clinic",
        "can_publish": True,
        "missing_permissions": [],
        "already_connected": False,
    }
    assert bound.status_code == 200, bound.text
    account = bound.json()
    assert (account["channel"], account["handle"], account["state"], account["can_publish"]) == (
        "threads",
        "synthetic.clinic",
        "TEST_ONLY",
        True,
    )
    assert account["permissions"] == ["threads_basic", "threads_content_publish"]
    assert account["capabilities"]["version"] == RECORD.version
    assert account["capabilities"]["video"] is True
    assert [a["id"] for a in listed.json()["items"]] == [account["id"]]
    for body in (found.text, bound.text, listed.text, caplog.text):
        assert LONG_TOKEN not in body
        assert SHORT_TOKEN not in body
        assert APP_SECRET not in body

    row = await _account_row(connection, world.a.tenant_id, account["id"])
    assert row.capability_version == RECORD.version
    # NRC-13: the uninstall and data deletion callbacks find the account by this.
    assert row.provider_user_id == USER_ID
    assert row.token_encrypted is not None
    assert LONG_TOKEN not in row.token_encrypted
    context = f"channel-account:{world.a.tenant_id}:{row.id}"
    assert TokenCipher(SecretStr(KEY)).decrypt(row.token_encrypted, context=context) == LONG_TOKEN
    assert row.token_expires_at is not None
    assert row.token_expires_at > datetime.now(UTC) + timedelta(days=59)
    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        session = await db.get(ThreadsConnectSession, UUID(connection_id))
    assert session is not None
    assert session.user_token_encrypted is None  # gone once bound
    assert state.split(".", 1)[1] not in session.state_hash


async def test_the_login_url_asks_only_for_publishing_permissions(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        f"{API}/integrations/threads/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )
    url = urlsplit(response.json()["authorization_url"])
    query = parse_qs(url.query)

    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://threads.com/oauth/authorize"
    assert query["client_id"] == [APP_ID]
    assert query["redirect_uri"] == [REDIRECT]
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["threads_basic,threads_content_publish"]
    assert query["state"][0].startswith(f"{world.a.tenant_id.hex}.")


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
    fake: FakeThreads,
    forge: Callable[[str], str],
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    calls = len(fake.calls)

    landing = await _callback(client, state=forge(state), code="good-code")
    after = await client.get(
        f"{API}/integrations/threads/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing == {"threads_connect": ["failed"], "reason": ["invalid_state"]}
    assert len(fake.calls) == calls  # Threads was never called
    assert after.json()["status"] == "AWAITING_SELECTION"


async def test_cancelled_expired_and_failed_logins_land_with_a_reason(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    cancelled_id, cancelled = await _start(client, auth, world.a.tenant_id)
    bad_code_id, bad_code = await _start(client, auth, world.a.tenant_id)
    expired_id, expired = await _start(client, auth, world.a.tenant_id)
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            update(ThreadsConnectSession)
            .where(ThreadsConnectSession.id == UUID(expired_id))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )

    results = [
        await _callback(client, state=cancelled, error="access_denied"),
        await _callback(client, state=bad_code, code="stolen-code"),
        await _callback(client, state=expired, code="good-code"),
    ]
    reasons = [
        (
            await client.get(
                f"{API}/integrations/threads/connections/{cid}",
                headers=auth("admin-a", world.a.tenant_id),
            )
        ).json()["error_code"]
        for cid in (cancelled_id, bad_code_id, expired_id)
    ]

    assert [r["threads_connect"] for r in results] == [["failed"]] * 3
    assert reasons == ["login_cancelled", "threads_error", "state_expired"]


async def test_only_the_admin_who_started_the_login_can_see_or_confirm_it(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/threads/connections/{connection_id}"
    body = {"threads_user_id": USER_ID}

    other_admin = await client.get(url, headers=auth("admin-a2", world.a.tenant_id))
    other_admin_confirm = await client.post(
        f"{url}/confirm", headers=auth("admin-a2", world.a.tenant_id), json=body
    )
    other_tenant = await client.post(
        f"{url}/confirm", headers=auth("admin-b", world.b.tenant_id), json=body
    )
    creator = await client.post(
        f"{url}/confirm", headers=auth("creator-a", world.a.tenant_id), json=body
    )
    anonymous = await client.post(f"{url}/confirm", json=body)

    assert other_admin.status_code == 404
    assert other_admin_confirm.status_code == 404
    assert other_tenant.status_code == 404
    assert creator.status_code == 403
    assert anonymous.status_code == 401


async def test_only_the_profile_the_login_returned_can_be_bound_and_only_once(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/threads/connections/{connection_id}/confirm"
    headers = auth("admin-a", world.a.tenant_id)

    swapped = await client.post(url, headers=headers, json={"threads_user_id": "1234"})
    first = await client.post(url, headers=headers, json={"threads_user_id": USER_ID})
    second = await client.post(url, headers=headers, json={"threads_user_id": USER_ID})
    invalid = await client.post(url, headers=headers, json={"threads_user_id": "../me"})

    assert swapped.status_code == 409
    assert swapped.json()["code"] == "ACCOUNT_NOT_OFFERED"
    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["code"] == "CONNECT_SESSION_CLOSED"
    assert invalid.status_code == 422


async def test_a_declined_publish_permission_blocks_publishing_with_a_reason(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeThreads
) -> None:
    fake.granted = frozenset({"threads_basic"})  # the person unticked publishing

    bound = await _connect(client, auth, world)

    assert bound.json()["state"] == "PERMISSION_MISSING"
    assert bound.json()["can_publish"] is False
    assert bound.json()["missing_permissions"] == ["threads_content_publish"]
    assert "threads_content_publish" in bound.json()["state_reason"]


@pytest.mark.parametrize(
    ("mode", "state", "can_publish"),
    [
        ("development", "TEST_ONLY", True),
        ("in_review", "PENDING_APP_REVIEW", False),
        ("live", "CONNECTED", True),
    ],
)
async def test_the_threads_app_mode_decides_whether_a_full_grant_can_publish(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    config: list[ThreadsConfig | None],
    mode: str,
    state: str,
    can_publish: bool,
) -> None:
    config[0] = _config(mode)

    bound = await _connect(client, auth, world)

    assert (bound.json()["state"], bound.json()["can_publish"]) == (state, can_publish)


async def test_the_capability_view_lists_what_this_app_publishes_to_threads(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]

    view = await client.get(
        f"{API}/channel-accounts/{account_id}/capabilities",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert view.status_code == 200, view.text
    assert view.json()["availability"] == "test_only"
    assert view.json()["capability_stale"] is False
    # The connector builds video too, but the publish flow sends text (with its link), single
    # image and image list (carousel) posts to Threads: approvals cover only those for it.
    assert view.json()["publishable_content_types"] == ["text", "image", "multi_image"]


async def test_connecting_over_the_tenant_limit_is_refused_and_binds_nothing(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await limits(connection, world.a.tenant_id, max_connected_accounts=0)

    refused = await _connect(client, auth, world)
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert refused.status_code == 409
    assert refused.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert listed.json()["items"] == []


async def test_reconnect_refreshes_the_same_account_only_for_the_same_profile(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeThreads
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    headers = auth("admin-a", world.a.tenant_id)
    await client.post(f"{API}/channel-accounts/{account_id}/disconnect", headers=headers)

    async def reconnect() -> dict[str, list[str]]:
        started = await client.post(
            f"{API}/integrations/threads/accounts/{account_id}/reconnect",
            headers=headers,
            json={"return_path": "/accounts"},
        )
        assert started.status_code == 201, started.text
        state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
        return await _callback(client, state=state, code="good-code")

    same = await reconnect()
    fake.profile_user_id = "17841409999999999"  # someone else logs in
    other = await reconnect()
    listed = (await client.get(f"{API}/channel-accounts", headers=headers)).json()["items"]

    assert same["threads_connect"] == ["reconnected"]
    assert other["threads_connect"] == ["failed"]
    assert [(a["id"], a["state"], a["provider_account_id"]) for a in listed] == [
        (account_id, "TEST_ONLY", USER_ID)
    ]


async def test_meta_check_and_reconnect_refuse_a_threads_account(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    headers = auth("admin-a", world.a.tenant_id)

    check = await client.post(f"{API}/channel-accounts/{account_id}/check", headers=headers)
    reconnect = await client.post(
        f"{API}/channel-accounts/{account_id}/reconnect", headers=headers, json={}
    )

    assert check.status_code == 409
    assert check.json()["code"] == "ACCOUNT_CHANNEL_MISMATCH"
    assert check.json()["details"] == {"channel": "threads"}
    assert reconnect.json()["code"] == "ACCOUNT_CHANNEL_MISMATCH"


async def test_threads_endpoints_do_not_reach_other_channels_or_tenants(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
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
        f"{API}/integrations/threads/accounts/{account_id}/check",
        headers=auth("admin-b", world.b.tenant_id),
    )
    not_threads = await client.post(
        f"{API}/integrations/threads/accounts/{facebook}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed_b = await client.get(
        f"{API}/channel-accounts", headers=auth("admin-b", world.b.tenant_id)
    )

    assert other_tenant.status_code == 404
    assert not_threads.status_code == 404
    assert listed_b.json()["items"] == []


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ("revoke", "REVOKED"),
        ("expire", "EXPIRED"),
        ("drop_scope", "PERMISSION_MISSING"),
    ],
)
async def test_check_reports_what_threads_says_now(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeThreads,
    change: str,
    state: str,
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    token = fake.tokens[LONG_TOKEN]
    if change == "revoke":
        token.valid = False
    elif change == "expire":
        token.valid, token.expires_at = False, int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())
    else:
        token.scopes = frozenset({"threads_basic"})

    checked = await client.post(
        f"{API}/integrations/threads/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == state
    assert checked.json()["can_publish"] is False
    assert checked.json()["state_reason"]


async def test_check_refreshes_a_token_with_30_days_or_less_left(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeThreads,
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    fake.tokens[LONG_TOKEN].expires_at = int((datetime.now(UTC) + timedelta(days=10)).timestamp())

    checked = await client.post(
        f"{API}/integrations/threads/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    row = await _account_row(connection, world.a.tenant_id, account_id)
    assert checked.json()["state"] == "TEST_ONLY"
    assert row.token_encrypted is not None
    context = f"channel-account:{world.a.tenant_id}:{row.id}"
    assert (
        TokenCipher(SecretStr(KEY)).decrypt(row.token_encrypted, context=context) == REFRESHED_TOKEN
    )
    assert row.token_expires_at is not None
    assert row.token_expires_at > datetime.now(UTC) + timedelta(days=59)


async def test_check_does_not_change_the_account_when_threads_is_down(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeThreads
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    fake.fail("debug", (503, {"error": {"message": "Service unavailable", "code": 2}}))

    checked = await client.post(
        f"{API}/integrations/threads/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert checked.status_code == 503
    assert listed.json()["items"][0]["state"] == "TEST_ONLY"


async def test_disconnect_forgets_the_threads_token(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]

    first = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )

    row = await _account_row(connection, world.a.tenant_id, account_id)
    assert first.json()["state"] == "DISCONNECTED"
    assert row.token_encrypted is None


async def test_connecting_answers_501_until_threads_is_configured(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, config: list[ThreadsConfig | None]
) -> None:
    config[0] = None

    started = await client.post(
        f"{API}/integrations/threads/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )

    assert started.status_code == 501


@pytest.mark.parametrize("path", ["https://evil.example/x", "//evil.example", "/ok?x=1"])
async def test_the_return_path_cannot_point_off_the_web_app(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, path: str
) -> None:
    response = await client.post(
        f"{API}/integrations/threads/connect",
        headers=auth("admin-a", world.a.tenant_id),
        json={"return_path": path},
    )

    assert response.status_code == 422


# ---- the pre-dispatch check the NRC-14 worker calls


async def _target_account(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> UUID:
    response = await _connect(client, auth, world)
    assert response.status_code == 200, response.text
    return UUID(response.json()["id"])


async def test_the_publish_target_carries_the_token_for_a_publishable_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    threads_api: HttpThreadsApi,
) -> None:
    account_id = await _target_account(client, connection, world, auth)

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await load_publish_target(
            db, world.a.tenant_id, account_id, _config(), threads_api
        )

    assert target.threads_user_id == USER_ID
    assert target.access_token.get_secret_value() == LONG_TOKEN
    assert LONG_TOKEN not in repr(target)


async def test_the_publish_target_refuses_another_tenants_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    threads_api: HttpThreadsApi,
) -> None:
    account_id = await _target_account(client, connection, world, auth)

    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        with pytest.raises(NotFoundError, match="Threads account not found"):
            await load_publish_target(db, world.b.tenant_id, account_id, _config(), threads_api)


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"state": AccountState.REVOKED}, "REVOKED"),
        ({"state": AccountState.DISCONNECTED}, "DISCONNECTED"),
        ({"granted_scopes": ["threads_basic"]}, "permission_missing"),
        ({"token_expires_at": datetime(2026, 1, 1, tzinfo=UTC)}, "token_expired"),
        ({"token_encrypted": "v1:k1:AAAA"}, "token_unreadable"),
    ],
    ids=["revoked", "disconnected", "scope-missing", "token-expired", "token-unreadable"],
)
async def test_the_publish_target_refuses_an_account_that_cannot_publish_now(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    threads_api: HttpThreadsApi,
    values: dict[str, object],
    reason: str,
) -> None:
    account_id = await _target_account(client, connection, world, auth)
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            update(ChannelAccount).where(ChannelAccount.id == account_id).values(**values)
        )

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), threads_api)

    assert refused.value.details is not None
    assert refused.value.details["reason"] == reason


async def test_the_publish_target_refreshes_a_token_that_is_due(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    threads_api: HttpThreadsApi,
) -> None:
    account_id = await _target_account(client, connection, world, auth)
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == account_id)
            .values(token_expires_at=datetime.now(UTC) + timedelta(days=5))
        )

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await load_publish_target(
            db, world.a.tenant_id, account_id, _config(), threads_api
        )

    assert target.access_token.get_secret_value() == REFRESHED_TOKEN


async def test_a_token_refused_during_a_send_marks_the_account_revoked(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    account_id = await _target_account(client, connection, world, auth)

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        await mark_access_lost(db, world.a.tenant_id, account_id)
        await db.commit()

    row = await _account_row(connection, world.a.tenant_id, str(account_id))
    assert row.state is AccountState.REVOKED


# ---- the HTTP client


async def test_tokens_travel_in_the_body_or_query_and_never_reach_an_error() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            400, json={"error": {"message": "Invalid OAuth access token", "code": 190}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        api = HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )
        with pytest.raises(ThreadsApiError) as failure:
            await api.publish(SecretStr("user-tok-SECRET"), USER_ID, "18000000000000001")
        with pytest.raises(ThreadsApiError):
            await api.profile(SecretStr("user-tok-SECRET"))

    post, get = seen
    assert post.url.path == f"/v1.0/{USER_ID}/threads_publish"
    assert "user-tok-SECRET" not in str(post.url)
    assert "access_token=user-tok-SECRET" in post.content.decode()
    assert get.url.params["access_token"] == "user-tok-SECRET"  # noqa: S105 (fake)
    assert failure.value.token_invalid
    assert "SECRET" not in str(failure.value)
    assert failure.value.__cause__ is None


async def test_an_unexpected_threads_answer_is_an_error_without_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "echoed-SECRET"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        api = HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )
        with pytest.raises(ThreadsApiError, match="unexpected") as failure:
            await api.profile(SecretStr("user-tok"))

    assert "SECRET" not in str(failure.value)


async def test_ids_that_could_change_the_url_path_are_refused() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    ) as http:
        api = HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )
        with pytest.raises(ValueError, match="not a Threads id"):
            await api.container_status(SecretStr("t"), "../me")
        with pytest.raises(ValueError, match="not a Threads id"):
            await api.publish(SecretStr("t"), "1\n2", "1")


async def test_threads_sessions_are_isolated_per_tenant(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _start(client, auth, world.a.tenant_id)

    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        rows = list(await db.scalars(select(ThreadsConnectSession)))

    assert rows == []


async def test_checking_a_disconnected_threads_account_changes_nothing(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeThreads
) -> None:
    account_id = (await _connect(client, auth, world)).json()["id"]
    headers = auth("admin-a", world.a.tenant_id)
    await client.post(f"{API}/channel-accounts/{account_id}/disconnect", headers=headers)
    calls = len(fake.calls)

    checked = await client.post(
        f"{API}/integrations/threads/accounts/{account_id}/check", headers=headers
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == "DISCONNECTED"
    assert len(fake.calls) == calls


async def test_the_publish_gate_lets_a_granted_publisher_send_built_threads_formats_only(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    account_id = UUID((await _connect(client, auth, world)).json()["id"])
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="publisher-a", roles=["publisher"]))
        await db.flush()
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="publisher-a", study_id=world.a.study_id
            )
        )
    api = SocialApi(client, auth, world.a.tenant_id)
    await api.team("Synthetic Threads", [account_id], ["publisher-a"], "publish")

    async def check(content_type: str) -> dict[str, object]:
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
        body: dict[str, object] = response.json()
        return body

    allowed = [await check(kind) for kind in ("text", "image", "multi_image")]
    # Built by the connector but not sent by the publish flow yet (a link goes out on a text
    # post, never as a post of its own), or not built at all.
    refused = [await check(kind) for kind in ("video", "link", "short_video", "story")]

    assert all(result["allowed"] is True for result in allowed)
    assert {result["reason"] for result in refused} == {"CONTENT_TYPE_NOT_AVAILABLE"}


async def test_the_sessions_table_is_tenant_isolated_with_least_privilege(
    connection: AsyncConnection,
) -> None:
    rls = (
        await connection.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                " WHERE relname = 'threads_connect_sessions'"
            )
        )
    ).one()
    grants = await connection.execute(
        text(
            "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'threads_connect_sessions'"
            " AND grantee IN ('marketing_app', 'marketing_worker')"
        )
    )

    assert (rls.relrowsecurity, rls.relforcerowsecurity) == (True, True)
    assert {(row.grantee, row.privilege_type) for row in grants} == {
        ("marketing_app", "SELECT"),
        ("marketing_app", "INSERT"),
        ("marketing_app", "UPDATE"),
    }
