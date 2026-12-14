# Connecting LinkedIn Pages and members (NRC-36). LinkedIn is simulated (tests/linkedin_fake.py);
# nothing here calls the real LinkedIn API.

import base64
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.api.routes.linkedin_accounts import get_linkedin_api, get_linkedin_config
from app.core.crypto import TokenCipher
from app.core.errors import AccountNotPublishableError, NotFoundError
from app.db.session import bind_tenant
from app.models import ChannelAccount, LinkedInConnectSession, Membership
from app.services.channel_accounts import MetaConfig
from app.services.channel_capabilities.linkedin import MEMBER_SCOPES, ORGANIZATION_SCOPES, RECORD
from app.services.linkedin_accounts import LinkedInConfig, StoredTokens, require_config
from app.services.linkedin_publishing import publish_target
from tests.conftest import AuthHeaders, Sessions, World, app_session, owner_session
from tests.linkedin_fake import (
    ACCESS_1,
    ACCESS_2,
    CLIENT_ID,
    MEMBER_ID,
    ORG_ADMIN,
    ORG_ANALYST,
    SECRETS,
    FakeLinkedIn,
    all_scopes,
)
from tests.social_world import limits

API = "/v1/marketing"
KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/linkedin/oauth/callback"
ADMIN_URN = f"urn:li:organization:{ORG_ADMIN}"
ANALYST_URN = f"urn:li:organization:{ORG_ANALYST}"
MEMBER_URN = f"urn:li:person:{MEMBER_ID}"


def _config(mode: str = "development", *, member_posting: bool = False) -> LinkedInConfig:
    return LinkedInConfig(
        client_id=CLIENT_ID,
        redirect_uri=f"https://api.example.org{CALLBACK}",
        web_app_url=WEB,
        api_version="202611",
        ttl=timedelta(minutes=10),
        mode=mode,
        member_posting=member_posting,
        cipher=TokenCipher(SecretStr(KEY)),
    )


@pytest.fixture
def fake() -> FakeLinkedIn:
    return FakeLinkedIn()


@pytest.fixture
def config() -> list[LinkedInConfig | None]:
    # A box, so a test can change the mode (or unset LinkedIn) after the client is built.
    return [_config()]


@pytest.fixture
async def linkedin_http(fake: FakeLinkedIn) -> AsyncIterator[httpx.AsyncClient]:
    async with fake.client() as http:
        yield http


def _meta_config() -> MetaConfig:
    # Meta configured too, so its endpoints get as far as the provider check.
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


def _meta_graph() -> object:
    # Never called: a LinkedIn account is refused before Meta is asked anything.
    return object()


@pytest.fixture
def app_overrides(
    fake: FakeLinkedIn, config: list[LinkedInConfig | None], linkedin_http: httpx.AsyncClient
) -> dict[Callable[..., object], Callable[..., object]]:
    # Meta is configured too, so its endpoints reach the provider check (the graph is never
    # called for a LinkedIn account).
    return {
        get_linkedin_api: lambda: fake.api(linkedin_http),
        get_linkedin_config: lambda: require_config(config[0]),
        get_meta_config: _meta_config,
        get_meta_graph: _meta_graph,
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
) -> tuple[str, str, dict[str, list[str]]]:
    response = await client.post(
        f"{API}/integrations/linkedin/connect", headers=auth(sub, tenant), json={}
    )
    assert response.status_code == 201, response.text
    url = urlsplit(response.json()["authorization_url"])
    query = parse_qs(url.query)
    return response.json()["connection_id"], query["state"][0], query


async def _callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    assert response.headers["cache-control"] == "no-store"
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    return parse_qs(urlsplit(location).query)


async def _connect(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, picks: list[str] | None = None
) -> httpx.Response:
    connection_id, state, _ = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    return await client.post(
        f"{API}/integrations/linkedin/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={"accounts": [{"provider_account_id": p} for p in (picks or [ADMIN_URN])]},
    )


async def _bind_tenant(connection: AsyncConnection, tenant_id: UUID) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )


async def test_an_admin_connects_a_page_where_they_may_post_without_exposing_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    connection_id, state, query = await _start(client, auth, world.a.tenant_id)
    landing = await _callback(client, state=state, code="good-code")
    found = await client.get(
        f"{API}/integrations/linkedin/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    bound = await client.post(
        f"{API}/integrations/linkedin/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={"accounts": [{"provider_account_id": ADMIN_URN}]},
    )
    account_id = bound.json()["items"][0]["id"]
    detail = await client.get(
        f"{API}/integrations/linkedin/accounts/{account_id}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    capabilities = await client.get(
        f"{API}/channel-accounts/{account_id}/capabilities",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert query["client_id"] == [CLIENT_ID]
    assert query["scope"][0].split(" ") == list(ORGANIZATION_SCOPES)
    assert landing == {
        "linkedin_connection": [connection_id],
        "linkedin_connect": ["select_accounts"],
    }
    assert [
        (c["provider_account_id"], c["role"], c["can_publish"], c["missing_permissions"])
        for c in found.json()["candidates"]
    ] == [
        (ADMIN_URN, "ADMINISTRATOR", True, []),
        (ANALYST_URN, "ANALYST", False, ["org_role:ADMINISTRATOR_OR_CONTENT_ADMINISTRATOR"]),
    ]
    assert bound.status_code == 200, bound.text
    account = bound.json()["items"][0]
    assert (account["channel"], account["provider_account_id"], account["handle"]) == (
        "linkedin",
        ADMIN_URN,
        "synthetic-clinic",
    )
    assert (account["state"], account["can_publish"]) == ("TEST_ONLY", True)
    assert account["capabilities"]["version"] == RECORD.version
    assert detail.json()["author_urn"] == ADMIN_URN
    assert detail.json()["kind"] == "organization"
    assert detail.json()["reconcilable"] is True
    assert detail.json()["metrics"]["member_statistics"] is False
    assert capabilities.json()["availability"] == "test_only"
    # The publish flow sends text, one image and an approved image list (multi-image post).
    assert capabilities.json()["publishable_content_types"] == ["text", "image", "multi_image"]
    assert capabilities.json()["capability_stale"] is False
    for body in (found.text, bound.text, detail.text, caplog.text):
        assert not any(secret in body for secret in SECRETS)
    # Every versioned call carried the pinned version; no token ever went into a URL.
    for request in fake.requests:
        assert not any(secret in str(request.url) for secret in SECRETS)
        if request.url.path.startswith("/rest/"):
            assert request.headers["linkedin-version"] == "202611"
            assert request.headers["x-restli-protocol-version"] == "2.0.0"

    await _bind_tenant(connection, world.a.tenant_id)
    row = (
        await connection.execute(
            select(ChannelAccount.token_encrypted, ChannelAccount.capability_version).where(
                ChannelAccount.id == UUID(account_id)
            )
        )
    ).one()
    session = (
        await connection.execute(
            select(LinkedInConnectSession.tokens_encrypted, LinkedInConnectSession.state_hash)
        )
    ).one()
    assert row.capability_version == RECORD.version
    assert ACCESS_1 not in row.token_encrypted
    stored = StoredTokens.unseal(
        TokenCipher(SecretStr(KEY)),
        row.token_encrypted,
        context=f"channel-account:{world.a.tenant_id}:{account_id}",
    )
    assert stored.access_token.get_secret_value() == ACCESS_1
    assert stored.refresh_token is not None
    assert session.tokens_encrypted is None
    assert state.split(".", 1)[1] not in session.state_hash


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
    fake: FakeLinkedIn,
    forge: Callable[[str], str],
) -> None:
    connection_id, state, _ = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    codes_before = len(fake.codes)

    landing = await _callback(client, state=forge(state), code="good-code")
    after = await client.get(
        f"{API}/integrations/linkedin/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing == {"linkedin_connect": ["failed"], "reason": ["invalid_state"]}
    assert len(fake.codes) == codes_before  # LinkedIn was never asked to swap a code
    assert after.json()["status"] == "AWAITING_SELECTION"


async def test_cancelled_expired_and_failed_logins_land_with_a_reason(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
) -> None:
    cancelled_id, cancelled, _ = await _start(client, auth, world.a.tenant_id)
    bad_id, bad, _ = await _start(client, auth, world.a.tenant_id)
    expired_id, expired, _ = await _start(client, auth, world.a.tenant_id)
    await _bind_tenant(connection, world.a.tenant_id)
    await connection.execute(
        text(
            "UPDATE linkedin_connect_sessions SET expires_at = now() - interval '1 second' "
            "WHERE id = :id"
        ),
        {"id": expired_id},
    )
    await _callback(client, state=cancelled, error="user_cancelled_authorize")
    await _callback(client, state=bad, code="stolen-code")
    await _callback(client, state=expired, code="good-code")
    fake.roles = {}
    none_id, none_state, _ = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=none_state, code="good-code")

    reasons = [
        (
            await client.get(
                f"{API}/integrations/linkedin/connections/{cid}",
                headers=auth("admin-a", world.a.tenant_id),
            )
        ).json()["error_code"]
        for cid in (cancelled_id, bad_id, expired_id, none_id)
    ]

    assert reasons == ["login_cancelled", "linkedin_error", "state_expired", "no_accounts"]


async def test_only_the_admin_who_started_the_login_can_see_or_bind_it(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    connection_id, state, _ = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    url = f"{API}/integrations/linkedin/connections/{connection_id}"
    pick = {"accounts": [{"provider_account_id": ADMIN_URN}]}

    other_admin = await client.get(url, headers=auth("admin-a2", world.a.tenant_id))
    other_tenant = await client.post(
        f"{url}/accounts", headers=auth("admin-b", world.b.tenant_id), json=pick
    )
    creator = await client.post(
        f"{url}/accounts", headers=auth("creator-a", world.a.tenant_id), json=pick
    )
    first = await client.post(
        f"{url}/accounts", headers=auth("admin-a", world.a.tenant_id), json=pick
    )
    again = await client.post(
        f"{url}/accounts", headers=auth("admin-a", world.a.tenant_id), json=pick
    )

    assert other_admin.status_code == 404
    assert other_tenant.status_code == 404
    assert creator.status_code == 403
    assert first.status_code == 200
    assert again.status_code == 409
    assert again.json()["code"] == "CONNECT_SESSION_CLOSED"


async def test_only_pages_linkedin_listed_with_a_role_that_may_post_can_be_bound(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeLinkedIn
) -> None:
    unknown = await _connect(client, auth, world, [ADMIN_URN, "urn:li:organization:999999"])
    connection_id, state, _ = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    fake.roles = {ORG_ANALYST: "ANALYST"}  # the admin role was removed after the login
    gone = await client.post(
        f"{API}/integrations/linkedin/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={"accounts": [{"provider_account_id": ADMIN_URN}]},
    )
    analyst = await _connect(client, auth, world, [ANALYST_URN])
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert unknown.status_code == 409
    assert unknown.json()["code"] == "ACCOUNT_NOT_OFFERED"
    assert gone.status_code == 409
    assert gone.json()["code"] == "ACCOUNT_NOT_OFFERED"
    # A Page with a role that cannot post connects, but cannot publish.
    assert analyst.json()["items"][0]["state"] == "PERMISSION_MISSING"
    assert analyst.json()["items"][0]["can_publish"] is False
    assert [a["provider_account_id"] for a in listed.json()["items"]] == [ANALYST_URN]


@pytest.mark.parametrize(
    ("mode", "state", "can_publish"),
    [("standard", "CONNECTED", True), ("in_review", "PENDING_APP_REVIEW", False)],
)
async def test_the_app_tier_decides_whether_a_full_grant_can_publish(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    config: list[LinkedInConfig | None],
    mode: str,
    state: str,
    can_publish: bool,
) -> None:
    config[0] = _config(mode)

    bound = await _connect(client, auth, world)

    assert (bound.json()["items"][0]["state"], bound.json()["items"][0]["can_publish"]) == (
        state,
        can_publish,
    )


async def test_member_posting_is_offered_only_when_switched_on(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
    config: list[LinkedInConfig | None],
) -> None:
    _, _, off_query = await _start(client, auth, world.a.tenant_id)
    config[0] = _config(member_posting=True)
    fake.scopes = all_scopes()
    connection_id, state, on_query = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    found = await client.get(
        f"{API}/integrations/linkedin/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    bound = await client.post(
        f"{API}/integrations/linkedin/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={"accounts": [{"provider_account_id": MEMBER_URN}]},
    )

    assert not set(MEMBER_SCOPES) & set(off_query["scope"][0].split(" "))
    assert set(MEMBER_SCOPES) <= set(on_query["scope"][0].split(" "))
    member = found.json()["candidates"][-1]
    assert (member["kind"], member["provider_account_id"], member["name"]) == (
        "member",
        MEMBER_URN,
        "Asha Rao",
    )
    assert bound.json()["items"][0]["state"] == "TEST_ONLY"
    assert bound.json()["items"][0]["permissions"] == sorted(MEMBER_SCOPES)


async def test_connections_over_the_tenant_limit_are_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await limits(connection, world.a.tenant_id, max_connected_accounts=0)

    refused = await _connect(client, auth, world)

    assert refused.status_code == 409
    assert refused.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert refused.json()["details"]["limit"] == "max_connected_accounts"


async def test_disconnect_forgets_the_tokens_and_meta_actions_are_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["items"][0]["id"]
    headers = auth("admin-a", world.a.tenant_id)

    meta_check = await client.post(f"{API}/channel-accounts/{account_id}/check", headers=headers)
    meta_reconnect = await client.post(
        f"{API}/channel-accounts/{account_id}/reconnect", headers=headers, json={}
    )
    other_tenant = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect",
        headers=auth("admin-b", world.b.tenant_id),
    )
    disconnected = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect", headers=headers
    )

    assert meta_check.status_code == 409
    assert meta_check.json()["code"] == "ACCOUNT_PROVIDER_MISMATCH"
    assert meta_reconnect.json()["code"] == "ACCOUNT_PROVIDER_MISMATCH"
    assert other_tenant.status_code == 404
    assert disconnected.json()["state"] == "DISCONNECTED"
    await _bind_tenant(connection, world.a.tenant_id)
    token = await connection.scalar(
        select(ChannelAccount.token_encrypted).where(ChannelAccount.id == UUID(account_id))
    )
    assert token is None


async def test_reconnect_refreshes_the_same_account(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    account_id = (await _connect(client, auth, world)).json()["items"][0]["id"]
    headers = auth("admin-a", world.a.tenant_id)
    await client.post(f"{API}/channel-accounts/{account_id}/disconnect", headers=headers)

    started = await client.post(
        f"{API}/integrations/linkedin/accounts/{account_id}/reconnect", headers=headers, json={}
    )
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    landing = await _callback(client, state=state, code="good-code")
    listed = await client.get(f"{API}/channel-accounts", headers=headers)

    assert landing["linkedin_connect"] == ["reconnected"]
    assert [(a["id"], a["state"]) for a in listed.json()["items"]] == [(account_id, "TEST_ONLY")]


async def test_check_refreshes_a_token_close_to_expiry(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
) -> None:
    account_id = (await _connect(client, auth, world)).json()["items"][0]["id"]
    await _age_tokens(connection, world.a.tenant_id, UUID(account_id), days_left=3)

    checked = await client.post(
        f"{API}/integrations/linkedin/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == "TEST_ONLY"
    tokens = await _tokens(connection, world.a.tenant_id, UUID(account_id))
    assert tokens.access_token.get_secret_value() == ACCESS_2
    assert ACCESS_2 not in checked.text


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ("revoked", "REVOKED"),
        ("role_removed", "PERMISSION_MISSING"),
        ("refresh_refused", "REVOKED"),
    ],
)
async def test_check_reports_what_linkedin_says_now(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
    change: str,
    state: str,
) -> None:
    account_id = (await _connect(client, auth, world)).json()["items"][0]["id"]
    if change == "revoked":
        fake.access_status = "revoked"
    elif change == "role_removed":
        fake.roles = {ORG_ADMIN: "ANALYST"}
    else:
        fake.refresh_ok = False
        await _age_tokens(connection, world.a.tenant_id, UUID(account_id), days_left=1)

    checked = await client.post(
        f"{API}/integrations/linkedin/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert (checked.json()["state"], checked.json()["can_publish"]) == (state, False)
    assert checked.json()["state_reason"]


async def test_check_changes_nothing_when_linkedin_is_down(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeLinkedIn
) -> None:
    account_id = (await _connect(client, auth, world)).json()["items"][0]["id"]
    fake.down = True

    checked = await client.post(
        f"{API}/integrations/linkedin/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    fake.down = False
    detail = await client.get(
        f"{API}/integrations/linkedin/accounts/{account_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 503
    assert detail.json()["account"]["state"] == "TEST_ONLY"


async def test_another_tenant_cannot_see_or_use_the_account(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
    linkedin_http: httpx.AsyncClient,
) -> None:
    account_id = UUID((await _connect(client, auth, world)).json()["items"][0]["id"])
    headers = auth("admin-b", world.b.tenant_id)

    detail = await client.get(f"{API}/integrations/linkedin/accounts/{account_id}", headers=headers)
    check = await client.post(
        f"{API}/integrations/linkedin/accounts/{account_id}/check", headers=headers
    )
    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        with pytest.raises(NotFoundError):
            await publish_target(
                db, world.b.tenant_id, _config(), fake.api(linkedin_http), account_id
            )

    assert (detail.status_code, check.status_code) == (404, 404)


async def test_dispatch_rechecks_the_account_with_linkedin(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeLinkedIn,
    linkedin_http: httpx.AsyncClient,
    sessions: Sessions,
) -> None:
    # Runs as marketing_worker, where the scheduler (NRC-14) will call it.
    account_id = UUID((await _connect(client, auth, world)).json()["items"][0]["id"])
    api = fake.api(linkedin_http)

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await publish_target(db, world.a.tenant_id, _config(), api, account_id)
    fake.roles = {}
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await publish_target(db, world.a.tenant_id, _config(), api, account_id)
    detail = await client.get(
        f"{API}/integrations/linkedin/accounts/{account_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert (target.author_urn, target.readable) == (ADMIN_URN, True)
    assert "SECRET" not in repr(target)
    assert refused.value.details == {
        "state": "PERMISSION_MISSING",
        "reason": detail.json()["account"]["state_reason"],
    }
    assert detail.json()["account"]["missing_permissions"] == [
        "org_role:ADMINISTRATOR_OR_CONTENT_ADMINISTRATOR"
    ]


async def test_connecting_answers_501_until_linkedin_is_configured(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, config: list[LinkedInConfig | None]
) -> None:
    config[0] = None

    started = await client.post(
        f"{API}/integrations/linkedin/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )

    assert started.status_code == 501


# ---- helpers


async def _tokens(connection: AsyncConnection, tenant_id: UUID, account_id: UUID) -> StoredTokens:
    await _bind_tenant(connection, tenant_id)
    stored = await connection.scalar(
        select(ChannelAccount.token_encrypted).where(ChannelAccount.id == account_id)
    )
    assert stored is not None
    return StoredTokens.unseal(
        TokenCipher(SecretStr(KEY)), stored, context=f"channel-account:{tenant_id}:{account_id}"
    )


async def _age_tokens(
    connection: AsyncConnection, tenant_id: UUID, account_id: UUID, *, days_left: int
) -> None:
    # Make the stored access token expire soon, as if it had been issued 60 - days_left ago.
    tokens = await _tokens(connection, tenant_id, account_id)
    aged = StoredTokens(
        access_token=tokens.access_token,
        access_expires_at=datetime.now(UTC) + timedelta(days=days_left),
        refresh_token=tokens.refresh_token,
        refresh_expires_at=tokens.refresh_expires_at,
    )
    sealed = aged.seal(
        TokenCipher(SecretStr(KEY)), context=f"channel-account:{tenant_id}:{account_id}"
    )
    await connection.execute(
        text("UPDATE channel_accounts SET token_encrypted = :t WHERE id = :id"),
        {"t": sealed, "id": account_id},
    )
