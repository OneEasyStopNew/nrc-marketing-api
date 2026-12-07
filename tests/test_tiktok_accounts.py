# Connecting TikTok creator accounts through Login Kit (NRC-35). TikTok is SIMULATED
# (tests/fake_tiktok.py): nothing here calls the real TikTok.

import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.api.routes.tiktok_accounts import get_tiktok_api, get_tiktok_config
from app.models import ChannelAccount, Membership, TikTokAccountProfile, TikTokConnectSession
from app.services.channel_accounts import MetaConfig
from app.services.channel_capabilities import tiktok as tiktok_record
from app.services.tiktok_accounts import (
    TikTokConfig,
    account_token_context,
    require_tiktok_config,
    unseal,
)
from app.services.tiktok_api import HttpTikTokApi
from tests.conftest import AuthHeaders, World, owner_session
from tests.fake_tiktok import PUBLIC_OPTIONS, Creator, FakeTikTok
from tests.social_world import add_account, limits
from tests.tiktok_support import (
    API,
    REDIRECT,
    WEB,
    callback,
    connect,
    http_api,
    start,
    tiktok_config,
)

pytestmark = pytest.mark.usefixtures("admins")


@pytest.fixture
def fake() -> FakeTikTok:
    tiktok = FakeTikTok()
    tiktok.add_creator(Creator("open-id-clinic-1", "Synthetic Clinic", "synthetic.clinic"))
    tiktok.add_creator(Creator("open-id-other-2", "Synthetic Other", "synthetic.other"), "other")
    return tiktok


@pytest.fixture
async def api(fake: FakeTikTok) -> AsyncIterator[HttpTikTokApi]:
    async for client in http_api(fake):
        yield client


@pytest.fixture
def config() -> list[TikTokConfig | None]:
    # A box, so a test can switch the audit mode (or unset TikTok) after the client is built.
    return [tiktok_config()]


@pytest.fixture
def app_overrides(
    api: HttpTikTokApi, config: list[TikTokConfig | None]
) -> dict[Callable[..., object], Callable[..., object]]:
    meta = MetaConfig(
        app_id="123456789",
        redirect_uri="https://api.example.org/webhooks/meta/oauth/callback",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode="development",
        cipher=tiktok_config().cipher,
    )
    return {
        get_tiktok_api: lambda: api,
        get_tiktok_config: lambda: require_tiktok_config(config[0]),
        # Meta is configured so its endpoints reach their channel check; Meta is never called.
        get_meta_config: lambda: meta,
        get_meta_graph: lambda: None,
    }


@pytest.fixture
async def admins(connection: AsyncConnection, world: World) -> None:
    for tenant, subs in (
        (world.a.tenant_id, ("admin-a", "admin-a2")),
        (world.b.tenant_id, ("admin-b",)),
    ):
        async with owner_session(connection, tenant) as db:
            db.add_all(Membership(tenant_id=tenant, user_sub=sub, roles=["admin"]) for sub in subs)


async def _bind(connection: AsyncConnection, tenant_id: UUID) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )


async def test_admin_connects_a_tiktok_account_without_exposing_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    connection_id, state = await start(client, auth, world.a.tenant_id)
    landing = await callback(client, state=state, code="good-code")
    found = await client.get(
        f"{API}/integrations/tiktok/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    confirmed = await client.post(
        f"{API}/integrations/tiktok/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed = await client.get(
        f"{API}/channel-accounts", headers=auth("creator-a", world.a.tenant_id)
    )

    assert landing == {"tiktok_connection": [connection_id], "tiktok_connect": ["confirm_account"]}
    candidate = found.json()["candidate"]
    assert (candidate["nickname"], candidate["username"], candidate["state"]) == (
        "Synthetic Clinic",
        "synthetic.clinic",
        "TEST_ONLY",
    )
    assert candidate["direct_post"]["status"] == "PRIVATE_ONLY"
    assert candidate["upload"]["status"] == "AVAILABLE"
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert body["account"]["channel"] == "tiktok"
    assert body["account"]["state"] == "TEST_ONLY"
    assert body["account"]["can_publish"] is True
    assert body["tiktok"]["app_audit"] == "unaudited"
    # Unaudited: only "only me" may be offered, whatever the creator's account allows.
    assert body["tiktok"]["privacy_level_options"] == ["SELF_ONLY"]
    assert body["tiktok"]["pull_from_url"] is True
    [item] = listed.json()["items"]
    assert (item["name"], item["handle"], item["provider_account_id"]) == (
        "Synthetic Clinic",
        "synthetic.clinic",
        "open-id-clinic-1",
    )
    assert item["capabilities"]["video"] is True
    for page in (found.text, confirmed.text, listed.text, caplog.text):
        assert "SIMULATED" not in page

    await _bind(connection, world.a.tenant_id)
    account = (
        await connection.execute(
            select(
                ChannelAccount.id,
                ChannelAccount.tenant_id,
                ChannelAccount.token_encrypted,
                ChannelAccount.capability_version,
            )
        )
    ).one()
    session = (
        await connection.execute(
            select(
                TikTokConnectSession.state_hash,
                TikTokConnectSession.token_encrypted,
                TikTokConnectSession.status,
            )
        )
    ).one()
    profile = (await connection.execute(select(TikTokAccountProfile.privacy_level_options))).one()
    assert account.token_encrypted is not None
    assert "SIMULATED" not in account.token_encrypted
    pair = unseal(
        tiktok_config().cipher,
        account.token_encrypted,
        context=account_token_context(account.tenant_id, account.id),
    )
    assert pair.access_token.get_secret_value().startswith("act.SIMULATED.")
    assert pair.refresh_token.get_secret_value().startswith("rft.SIMULATED.")
    assert account.capability_version == tiktok_record.RECORD.version
    assert state.split(".", 1)[1] not in session.state_hash
    assert session.token_encrypted is None
    assert session.status == "COMPLETED"
    assert profile.privacy_level_options == [
        "FOLLOWER_OF_CREATOR",
        "MUTUAL_FOLLOW_FRIENDS",
        "SELF_ONLY",
    ]


async def test_the_login_url_asks_tiktok_for_posting_scopes_only(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        f"{API}/integrations/tiktok/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )
    url = urlsplit(response.json()["authorization_url"])
    query = parse_qs(url.query)

    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://www.tiktok.com/v2/auth/authorize/"
    assert query["client_key"] == ["simulated-client"]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == [REDIRECT]
    assert query["scope"] == ["user.info.basic,video.publish,video.upload"]
    assert query["disable_auto_auth"] == ["1"]
    assert query["state"][0].startswith(f"{world.a.tenant_id.hex}.")
    # Web Login Kit documents no PKCE; this confidential server flow does not send one.
    assert "code_challenge" not in query


@pytest.mark.parametrize(
    "forge",
    [
        lambda s: s,  # replayed
        lambda s: s.split(".")[0] + ".not-the-secret",
        lambda s: uuid4().hex + "." + s.split(".")[1],  # right secret, another tenant
        lambda s: s.split(".")[0] + ".",
        lambda s: "garbage",
        lambda s: "",
    ],
    ids=["replay", "wrong-secret", "other-tenant", "no-secret", "malformed", "empty"],
)
async def test_a_replayed_or_forged_state_is_refused_and_changes_nothing(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
    forge: Callable[[str], str],
) -> None:
    connection_id, state = await start(client, auth, world.a.tenant_id)
    await callback(client, state=state, code="good-code")
    exchanges = fake.calls("exchange")

    landing = await callback(client, state=forge(state), code="other")
    after = await client.get(
        f"{API}/integrations/tiktok/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing == {"tiktok_connect": ["failed"], "reason": ["invalid_state"]}
    assert fake.calls("exchange") == exchanges  # TikTok was never called
    assert after.json()["status"] == "AWAITING_CONFIRMATION"
    assert after.json()["candidate"]["username"] == "synthetic.clinic"


async def test_cancelled_expired_and_failed_logins_land_with_a_reason(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
) -> None:
    cancelled_id, cancelled = await start(client, auth, world.a.tenant_id)
    bad_code_id, bad_code = await start(client, auth, world.a.tenant_id)
    expired_id, expired = await start(client, auth, world.a.tenant_id)
    down_id, down = await start(client, auth, world.a.tenant_id)
    await _bind(connection, world.a.tenant_id)
    await connection.execute(
        text(
            "UPDATE tiktok_connect_sessions SET expires_at = now() - interval '1 second' "
            "WHERE id = :id"
        ),
        {"id": expired_id},
    )
    fake.inject("/v2/post/publish/creator_info/query/", 503, "internal_error")

    results = [
        await callback(client, state=cancelled, error="access_denied"),
        await callback(client, state=bad_code, code="stolen-code"),
        await callback(client, state=expired, code="good-code"),
        await callback(client, state=down, code="good-code"),
    ]
    reasons = [
        (
            await client.get(
                f"{API}/integrations/tiktok/connections/{cid}",
                headers=auth("admin-a", world.a.tenant_id),
            )
        ).json()["error_code"]
        for cid in (cancelled_id, bad_code_id, expired_id, down_id)
    ]

    assert [r["tiktok_connect"] for r in results] == [["failed"]] * 4
    assert reasons == ["login_cancelled", "tiktok_error", "state_expired", "tiktok_error"]
    # The grant from the login whose creator_info failed was handed back.
    assert fake.revoked == ["open-id-clinic-1"]


async def test_only_the_admin_who_started_the_login_can_see_or_confirm_it(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    connection_id, state = await start(client, auth, world.a.tenant_id)
    await callback(client, state=state, code="good-code")
    url = f"{API}/integrations/tiktok/connections/{connection_id}"

    other_admin = await client.post(f"{url}/confirm", headers=auth("admin-a2", world.a.tenant_id))
    other_tenant = await client.post(f"{url}/confirm", headers=auth("admin-b", world.b.tenant_id))
    creator = await client.post(f"{url}/confirm", headers=auth("creator-a", world.a.tenant_id))
    no_token = await client.post(f"{url}/confirm")
    first = await client.post(f"{url}/confirm", headers=auth("admin-a", world.a.tenant_id))
    again = await client.post(f"{url}/confirm", headers=auth("admin-a", world.a.tenant_id))

    assert other_admin.status_code == 404
    assert other_tenant.status_code == 404
    assert creator.status_code == 403
    assert no_token.status_code == 401
    assert first.status_code == 200
    assert again.status_code == 409
    assert again.json()["code"] == "CONNECT_SESSION_CLOSED"


async def test_a_declined_publish_scope_blocks_direct_posting_with_a_reason(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeTikTok
) -> None:
    fake.creators["open-id-clinic-1"].scopes = ("user.info.basic", "video.upload")

    confirmed = (await connect(client, auth, world.a.tenant_id)).json()

    assert confirmed["account"]["state"] == "PERMISSION_MISSING"
    assert confirmed["account"]["can_publish"] is False
    assert confirmed["account"]["missing_permissions"] == ["video.publish"]
    assert confirmed["tiktok"]["direct_post"]["status"] == "NOT_GRANTED"
    assert confirmed["tiktok"]["upload"]["status"] == "AVAILABLE"
    assert "video.publish" in confirmed["account"]["state_reason"]


@pytest.mark.parametrize(
    ("audited", "options", "state", "direct", "offered"),
    [
        (True, PUBLIC_OPTIONS, "CONNECTED", "AVAILABLE", list(PUBLIC_OPTIONS)),
        (False, PUBLIC_OPTIONS, "TEST_ONLY", "BLOCKED", ["SELF_ONLY"]),
        (False, ("FOLLOWER_OF_CREATOR", "SELF_ONLY"), "TEST_ONLY", "PRIVATE_ONLY", ["SELF_ONLY"]),
    ],
    ids=["audited", "unaudited-public-account", "unaudited-private-account"],
)
async def test_the_audit_decides_what_posting_is_offered(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
    config: list[TikTokConfig | None],
    audited: bool,
    options: tuple[str, ...],
    state: str,
    direct: str,
    offered: list[str],
) -> None:
    config[0] = tiktok_config(audited=audited)
    fake.creators["open-id-clinic-1"].privacy_level_options = options

    body = (await connect(client, auth, world.a.tenant_id)).json()

    assert body["account"]["state"] == state
    assert body["tiktok"]["direct_post"]["status"] == direct
    assert body["tiktok"]["privacy_level_options"] == offered


async def test_check_refreshes_a_due_token_and_reads_the_creator_again(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
) -> None:
    fake.access_ttl = 60  # due at once (refreshed when under 10 minutes are left)
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    old_refresh = set(fake.refresh)
    fake.creators["open-id-clinic-1"].comment_disabled = True

    checked = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["tiktok"]["comment_disabled"] is True
    assert fake.calls("refresh") == 1
    # The refresh token was replaced; the stored one is the new one.
    assert not old_refresh & set(fake.refresh)
    await _bind(connection, world.a.tenant_id)
    stored = await connection.scalar(select(ChannelAccount.token_encrypted))
    assert stored is not None
    pair = unseal(
        tiktok_config().cipher,
        stored,
        context=account_token_context(world.a.tenant_id, UUID(account_id)),
    )
    assert pair.refresh_token.get_secret_value() in fake.refresh


@pytest.mark.parametrize(
    ("break_it", "state"),
    [
        (lambda fake: fake.refresh.clear(), "REVOKED"),
        (lambda fake: fake.access.clear() or fake.refresh.clear(), "REVOKED"),
    ],
    ids=["refresh-refused", "token-and-refresh-refused"],
)
async def test_check_marks_lost_access_and_forgets_the_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
    break_it: Callable[[FakeTikTok], object],
    state: str,
) -> None:
    fake.access_ttl = 60
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    break_it(fake)

    checked = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["account"]["state"] == state
    assert checked.json()["account"]["can_publish"] is False
    assert checked.json()["tiktok"]["direct_post"]["status"] == "BLOCKED"
    await _bind(connection, world.a.tenant_id)
    assert await connection.scalar(select(ChannelAccount.token_encrypted)) is None


async def test_check_with_a_rejected_access_token_refreshes_once_and_retries(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeTikTok
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    fake.access.clear()  # TikTok no longer takes the access token; the refresh token works

    checked = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert checked.json()["account"]["state"] == "TEST_ONLY"
    assert fake.calls("refresh") == 1


async def test_check_does_not_change_the_account_when_tiktok_is_down(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeTikTok
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    fake.inject("/v2/post/publish/creator_info/query/", 429, "rate_limit_exceeded")

    checked = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert checked.status_code == 503
    assert checked.json()["retryable"] is True
    assert listed.json()["items"][0]["state"] == "TEST_ONLY"


async def test_a_creator_tiktok_holds_back_is_blocked_now_not_disconnected(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeTikTok
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    fake.creators["open-id-clinic-1"].blocked = "spam_risk_too_many_posts"

    checked = (
        await client.post(
            f"{API}/integrations/tiktok/accounts/{account_id}/check",
            headers=auth("admin-a", world.a.tenant_id),
        )
    ).json()

    assert checked["account"]["state"] == "TEST_ONLY"
    assert checked["tiktok"]["direct_post"]["status"] == "BLOCKED"
    assert "spam_risk_too_many_posts" in checked["tiktok"]["direct_post"]["reason"]


async def test_disconnect_revokes_at_tiktok_keeps_the_account_and_forgets_the_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    url = f"{API}/integrations/tiktok/accounts/{account_id}/disconnect"

    by_creator = await client.post(url, headers=auth("creator-a", world.a.tenant_id))
    by_other_tenant = await client.post(url, headers=auth("admin-b", world.b.tenant_id))
    first = await client.post(url, headers=auth("admin-a", world.a.tenant_id))
    again = await client.post(url, headers=auth("admin-a", world.a.tenant_id))

    assert by_creator.status_code == 403
    assert by_other_tenant.status_code == 404
    assert first.json()["state"] == "DISCONNECTED"
    assert first.json()["can_publish"] is False
    assert again.json() == first.json()
    assert fake.revoked == ["open-id-clinic-1"]
    assert not fake.access  # TikTok no longer honours the grant
    await _bind(connection, world.a.tenant_id)
    assert await connection.scalar(select(ChannelAccount.token_encrypted)) is None


async def test_disconnect_still_forgets_the_tokens_when_tiktok_is_down(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeTikTok,
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    fake.inject("/v2/oauth/revoke/", exc=httpx.ConnectError)

    gone = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert gone.json()["state"] == "DISCONNECTED"
    await _bind(connection, world.a.tenant_id)
    assert await connection.scalar(select(ChannelAccount.token_encrypted)) is None


async def test_reconnect_refreshes_the_same_account_and_refuses_another_creator(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, fake: FakeTikTok
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )
    fake.codes["good-code-2"] = "open-id-clinic-1"

    wrong_id, wrong = await start(client, auth, world.a.tenant_id, reconnect=account_id)
    mismatch = await callback(client, state=wrong, code="other")
    right_id, right = await start(client, auth, world.a.tenant_id, reconnect=account_id)
    await callback(client, state=right, code="good-code-2")
    confirmed = await client.post(
        f"{API}/integrations/tiktok/connections/{right_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
    )
    failed = await client.get(
        f"{API}/integrations/tiktok/connections/{wrong_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert mismatch["tiktok_connect"] == ["failed"]
    assert failed.json()["error_code"] == "account_mismatch"
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["account"]["id"] == account_id
    assert confirmed.json()["account"]["state"] == "TEST_ONLY"
    assert confirmed.json()["account"]["disconnected_at"] is None
    assert len(listed.json()["items"]) == 1  # same row, no duplicate
    assert "open-id-other-2" in fake.revoked  # the other creator's grant was handed back


async def test_connecting_past_the_tenant_limit_is_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await add_account(connection, world.a.tenant_id, name="Synthetic Page")
    await limits(connection, world.a.tenant_id, max_connected_accounts=1)

    refused = await connect(client, auth, world.a.tenant_id)
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert refused.status_code == 409
    assert refused.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert [a["channel"] for a in listed.json()["items"]] == ["facebook"]


async def test_tiktok_and_meta_actions_refuse_each_others_accounts(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tiktok_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]
    page_id = await add_account(connection, world.a.tenant_id, name="Synthetic Page")
    headers = auth("admin-a", world.a.tenant_id)

    meta_check = await client.post(f"{API}/channel-accounts/{tiktok_id}/check", headers=headers)
    meta_reconnect = await client.post(
        f"{API}/channel-accounts/{tiktok_id}/reconnect", headers=headers, json={}
    )
    tiktok_check = await client.post(
        f"{API}/integrations/tiktok/accounts/{page_id}/check", headers=headers
    )
    unknown = await client.post(
        f"{API}/integrations/tiktok/accounts/{uuid4()}/check", headers=headers
    )

    assert [r.status_code for r in (meta_check, meta_reconnect, tiktok_check)] == [409] * 3
    assert meta_check.json()["details"]["use"] == (
        f"/integrations/tiktok/accounts/{tiktok_id}/check"
    )
    assert tiktok_check.json()["code"] == "WRONG_CHANNEL"
    assert unknown.status_code == 404


async def test_tiktok_accounts_are_isolated_per_tenant(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]

    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-b", world.b.tenant_id))
    checked = await client.post(
        f"{API}/integrations/tiktok/accounts/{account_id}/check",
        headers=auth("admin-b", world.b.tenant_id),
    )

    assert listed.json() == {"items": [], "next_cursor": None}
    assert checked.status_code == 404


async def test_the_registry_shows_a_connected_tiktok_account_as_test_only(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    account_id = (await connect(client, auth, world.a.tenant_id)).json()["account"]["id"]

    capabilities = await client.get(
        f"{API}/channel-accounts/{account_id}/capabilities",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert capabilities.status_code == 200, capabilities.text
    body = capabilities.json()
    assert (body["network"], body["availability"], body["capability_stale"]) == (
        "tiktok",
        "test_only",
        False,
    )
    assert body["publishable_content_types"] == ["image", "multi_image", "video", "short_video"]


async def test_connecting_answers_501_until_tiktok_is_configured(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, config: list[TikTokConfig | None]
) -> None:
    config[0] = None

    started = await client.post(
        f"{API}/integrations/tiktok/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )

    assert started.status_code == 501


@pytest.mark.parametrize("path", ["https://evil.example/x", "//evil.example", "/ok?x=1", "x"])
async def test_the_return_path_cannot_point_off_the_web_app(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, path: str
) -> None:
    response = await client.post(
        f"{API}/integrations/tiktok/connect",
        headers=auth("admin-a", world.a.tenant_id),
        json={"return_path": path},
    )

    assert response.status_code == 422


async def test_an_expired_login_cannot_be_confirmed(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    connection_id, state = await start(client, auth, world.a.tenant_id)
    await callback(client, state=state, code="good-code")
    await _bind(connection, world.a.tenant_id)
    await connection.execute(
        text("UPDATE tiktok_connect_sessions SET expires_at = :t"),
        {"t": datetime.now(UTC) - timedelta(seconds=1)},
    )

    confirmed = await client.post(
        f"{API}/integrations/tiktok/connections/{connection_id}/confirm",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert confirmed.status_code == 409
    assert confirmed.json()["details"] == {"status": "expired"}


async def test_tiktok_tables_are_tenant_isolated_with_least_privilege(
    connection: AsyncConnection, world: World, client: httpx.AsyncClient, auth: AuthHeaders
) -> None:
    await connect(client, auth, world.a.tenant_id)
    tables = ["tiktok_connect_sessions", "tiktok_account_profiles"]
    rls = await connection.execute(
        text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE relname = ANY(:tables)"
        ),
        {"tables": tables},
    )
    grants = await connection.execute(
        text(
            "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants"
            " WHERE grantee IN ('marketing_app', 'marketing_worker') AND table_name = ANY(:tables)"
        ),
        {"tables": tables},
    )
    granted: dict[tuple[str, str], set[str]] = {}
    for row in grants:
        granted.setdefault((row.grantee, row.table_name), set()).add(row.privilege_type)
    # Without a tenant bound, the API role sees no rows at all.
    await connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    unbound = await connection.scalar(text("SELECT count(*) FROM tiktok_account_profiles"))
    await _bind(connection, world.b.tenant_id)
    other = await connection.scalar(text("SELECT count(*) FROM tiktok_connect_sessions"))

    assert {r.relname: (r.relrowsecurity, r.relforcerowsecurity) for r in rls} == dict.fromkeys(
        tables, (True, True)
    )
    # No deletes; the worker gets its grants when NRC-14 starts sending.
    assert granted == {
        ("marketing_app", "tiktok_connect_sessions"): {"SELECT", "INSERT", "UPDATE"},
        ("marketing_app", "tiktok_account_profiles"): {"SELECT", "INSERT", "UPDATE"},
    }
    assert (unbound, other) == (0, 0)
