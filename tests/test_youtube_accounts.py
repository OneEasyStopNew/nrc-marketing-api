# Connecting YouTube channels through Google sign-in (NRC-37), and the pre-upload account check.
# Google and YouTube are SIMULATED (tests/fake_youtube.py); nothing here calls Google.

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
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.api.youtube_deps import get_optional_youtube_api, get_optional_youtube_config
from app.core.crypto import TokenCipher
from app.core.errors import AccountNotPublishableError, NotFoundError
from app.db.session import bind_tenant
from app.models import ChannelAccount, Membership, YouTubeConnectSession
from app.services.channel_accounts import MetaConfig
from app.services.channel_capabilities.youtube import RECORD
from app.services.youtube_accounts import YouTubeConfig, load_publish_target
from app.services.youtube_api import READONLY_SCOPE, REQUESTED_SCOPES, UPLOAD_SCOPE
from app.services.youtube_publishing import PrivacyStatus
from tests.conftest import (
    AuthHeaders,
    Sessions,
    World,
    as_role,
    bind_test_tenant,
    owner_session,
)
from tests.fake_youtube import CHANNEL_ID, FakeYouTube
from tests.social_world import API, Api, SocialWorld, limits, seed_social_world

KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/youtube/oauth/callback"
REDIRECT = f"https://api.example.org{CALLBACK}"
YT = f"{API}/integrations/youtube"


def _config(mode: str = "testing") -> YouTubeConfig:
    return YouTubeConfig(
        client_id="123456789012-abcdefghijklmnop.apps.googleusercontent.com",
        redirect_uri=REDIRECT,
        accounts_base_url="https://accounts.google.com",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode=mode,
        cipher=TokenCipher(SecretStr(KEY)),
    )


class NoMeta:
    # Any call would mean a Google token reached the Meta client.
    def __getattr__(self, name: str) -> Callable[..., object]:
        raise AssertionError(f"Meta was called: {name}")


@pytest.fixture
def fake() -> FakeYouTube:
    return FakeYouTube()


@pytest.fixture
def config() -> list[YouTubeConfig | None]:
    # A box, so a test can change the mode (or unset Google) after the client is built.
    return [_config()]


@pytest.fixture
async def http(fake: FakeYouTube) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=fake.transport()) as client:
        yield client


@pytest.fixture
def app_overrides(
    fake: FakeYouTube, config: list[YouTubeConfig | None], http: httpx.AsyncClient
) -> dict[Callable[..., object], Callable[..., object]]:
    meta = MetaConfig(
        app_id="123456789",
        redirect_uri="https://api.example.org/webhooks/meta/oauth/callback",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode="development",
        cipher=TokenCipher(SecretStr(KEY)),
    )
    return {
        get_optional_youtube_config: lambda: config[0],
        get_optional_youtube_api: lambda: fake.api(http),
        get_meta_config: lambda: meta,
        get_meta_graph: NoMeta,
    }


@pytest.fixture
async def social(connection: AsyncConnection, world: World) -> SocialWorld:
    # Admins admin-a / admin-b, publishers, and three Meta accounts in A and one in B.
    return await seed_social_world(connection, world)


@pytest.fixture
def api_a(client: httpx.AsyncClient, auth: AuthHeaders, world: World, social: SocialWorld) -> Api:
    return Api(client, auth, world.a.tenant_id)


async def _start(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> tuple[str, str, str]:
    response = await client.post(
        f"{YT}/connect", headers=auth(sub, tenant), json={"return_path": "/accounts"}
    )
    assert response.status_code == 201, response.text
    url = response.json()["authorization_url"]
    return response.json()["connection_id"], parse_qs(urlsplit(url).query)["state"][0], url


async def _callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    assert response.headers["cache-control"] == "no-store"
    return parse_qs(urlsplit(location).query)


async def _connect(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    fake: FakeYouTube,
    tenant: UUID,
    *,
    sub: str = "admin-a",
    user: str = "google-user-1",
) -> httpx.Response:
    connection_id, state, url = await _start(client, auth, tenant, sub)
    landing = await _callback(client, state=state, code=fake.consent(url, user=user))
    assert landing["youtube_connect"] == ["select_channel"], landing
    channel = fake.channels[user].id
    return await client.post(
        f"{YT}/connections/{connection_id}/channel",
        headers=auth(sub, tenant),
        json={"channel_id": channel},
    )


async def _youtube_rows(connection: AsyncConnection, tenant: UUID) -> int:
    await bind_test_tenant(connection, tenant)
    return len(
        (
            await connection.execute(
                select(ChannelAccount.id).where(ChannelAccount.channel == "youtube")
            )
        ).all()
    )


async def test_an_admin_connects_a_channel_without_exposing_tokens(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    connection_id, state, url = await _start(client, auth, world.a.tenant_id)
    landing = await _callback(client, state=state, code=fake.consent(url))
    found = await client.get(
        f"{YT}/connections/{connection_id}", headers=auth("admin-a", world.a.tenant_id)
    )
    bound = await client.post(
        f"{YT}/connections/{connection_id}/channel",
        headers=auth("admin-a", world.a.tenant_id),
        json={"channel_id": CHANNEL_ID},
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert landing == {"youtube_connection": [connection_id], "youtube_connect": ["select_channel"]}
    assert found.json()["candidates"] == [
        {
            "channel_id": CHANNEL_ID,
            "title": "Synthetic Research Clinic",
            "handle": "@syntheticclinic",
            "can_publish": True,
            "missing_permissions": [],
            "already_connected": False,
        }
    ]
    assert bound.status_code == 200, bound.text
    account = bound.json()
    assert (account["channel"], account["state"], account["can_publish"]) == (
        "youtube",
        "TEST_ONLY",
        True,
    )
    assert account["capabilities"]["version"] == RECORD.version
    assert account["capabilities"]["video"] is True
    assert account["id"] in [a["id"] for a in listed.json()["items"]]
    secrets_seen = [*fake.refresh_tokens, *fake.access_tokens]
    for body in (found.text, bound.text, listed.text, caplog.text):
        assert not any(token in body for token in secrets_seen)

    await bind_test_tenant(connection, world.a.tenant_id)
    row = (
        await connection.execute(
            select(
                ChannelAccount.id,
                ChannelAccount.token_encrypted,
                ChannelAccount.token_expires_at,
                ChannelAccount.capability_version,
            ).where(ChannelAccount.channel == "youtube")
        )
    ).one()
    session = (
        await connection.execute(
            select(
                YouTubeConnectSession.refresh_token_encrypted,
                YouTubeConnectSession.code_verifier_encrypted,
                YouTubeConnectSession.state_hash,
            )
        )
    ).one()
    refresh = TokenCipher(SecretStr(KEY)).decrypt(
        row.token_encrypted, context=f"channel-account:{world.a.tenant_id}:{row.id}"
    )
    assert refresh in fake.refresh_tokens
    assert refresh not in row.token_encrypted
    assert row.capability_version == RECORD.version
    # Testing-status consent screens: Google ends the refresh token after 7 days.
    assert row.token_expires_at - datetime.now(UTC) > timedelta(days=6, hours=23)
    assert session.refresh_token_encrypted is None
    assert state.split(".", 1)[1] not in session.state_hash


async def test_the_sign_in_asks_for_offline_access_with_pkce_and_only_the_upload_scopes(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, social: SocialWorld
) -> None:
    _, state, url = await _start(client, auth, world.a.tenant_id)
    parts = urlsplit(url)
    query = parse_qs(parts.query)

    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    assert query["scope"][0].split(" ") == [UPLOAD_SCOPE, READONLY_SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["code_challenge"][0]) == 43
    assert query["redirect_uri"] == [REDIRECT]
    assert state.startswith(f"{world.a.tenant_id.hex}.")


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
    fake: FakeYouTube,
    social: SocialWorld,
    forge: Callable[[str], str],
) -> None:
    connection_id, state, url = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code=fake.consent(url))
    calls = len(fake.requests)

    landing = await _callback(client, state=forge(state), code=fake.consent(url))
    after = await client.get(
        f"{YT}/connections/{connection_id}", headers=auth("admin-a", world.a.tenant_id)
    )

    assert landing == {"youtube_connect": ["failed"], "reason": ["invalid_state"]}
    assert len(fake.requests) == calls  # Google was never called
    assert after.json()["status"] == "AWAITING_SELECTION"


async def test_a_code_from_another_sign_in_fails_the_pkce_check(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    _, _, url_a = await _start(client, auth, world.a.tenant_id)
    id_b, state_b, _ = await _start(client, auth, world.a.tenant_id)

    # A code issued for sign-in A's challenge, delivered with sign-in B's state.
    landing = await _callback(client, state=state_b, code=fake.consent(url_a))
    failed = await client.get(
        f"{YT}/connections/{id_b}", headers=auth("admin-a", world.a.tenant_id)
    )

    assert landing["youtube_connect"] == ["failed"]
    assert failed.json()["error_code"] == "google_error"


async def test_cancelled_expired_and_incomplete_sign_ins_land_with_a_reason(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    cancelled_id, cancelled, _ = await _start(client, auth, world.a.tenant_id)
    expired_id, expired, expired_url = await _start(client, auth, world.a.tenant_id)
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(
        text(
            "UPDATE youtube_connect_sessions SET expires_at = now() - interval '1 second' "
            "WHERE id = :id"
        ),
        {"id": expired_id},
    )
    await _callback(client, state=cancelled, error="access_denied")
    await _callback(client, state=expired, code=fake.consent(expired_url))
    fake.give_refresh_token = False
    no_refresh_id, no_refresh, url = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=no_refresh, code=fake.consent(url))
    fake.give_refresh_token = True
    no_channel_id, no_channel, url = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=no_channel, code=fake.consent(url, user="google-user-3"))

    codes = [
        (await client.get(f"{YT}/connections/{cid}", headers=headers)).json()["error_code"]
        for cid in (cancelled_id, expired_id, no_refresh_id, no_channel_id)
    ]

    assert codes == ["login_cancelled", "state_expired", "no_refresh_token", "no_channel"]


async def test_only_the_admin_who_started_the_sign_in_can_see_or_finish_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="admin-a2", roles=["admin"]))
    connection_id, state, url = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code=fake.consent(url))
    pick = {"channel_id": CHANNEL_ID}
    path = f"{YT}/connections/{connection_id}"

    other_admin = await client.post(
        f"{path}/channel", headers=auth("admin-a2", world.a.tenant_id), json=pick
    )
    other_tenant = await client.get(path, headers=auth("admin-b", world.b.tenant_id))
    publisher = await client.post(
        f"{path}/channel", headers=auth("publisher-a", world.a.tenant_id), json=pick
    )
    anonymous = await client.get(path)

    assert other_admin.status_code == 404
    assert other_tenant.status_code == 404
    assert publisher.status_code == 403
    assert anonymous.status_code == 401


async def test_a_channel_the_sign_in_did_not_list_cannot_be_bound(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    connection_id, state, url = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code=fake.consent(url))

    response = await client.post(
        f"{YT}/connections/{connection_id}/channel",
        headers=auth("admin-a", world.a.tenant_id),
        json={"channel_id": "UCsyntheticOtherChann002"},
    )
    bad_id = await client.post(
        f"{YT}/connections/{connection_id}/channel",
        headers=auth("admin-a", world.a.tenant_id),
        json={"channel_id": "UC/../evil"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "ACCOUNT_NOT_OFFERED"
    assert bad_id.status_code == 422


async def test_a_sign_in_binds_once(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    first = await _connect(client, auth, fake, world.a.tenant_id)
    connection = (
        await client.post(f"{YT}/connect", headers=auth("admin-a", world.a.tenant_id), json={})
    ).json()
    url = connection["authorization_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    await _callback(client, state=state, code=fake.consent(url))
    bind = f"{YT}/connections/{connection['connection_id']}/channel"
    again = await client.post(
        bind, headers=auth("admin-a", world.a.tenant_id), json={"channel_id": CHANNEL_ID}
    )
    twice = await client.post(
        bind, headers=auth("admin-a", world.a.tenant_id), json={"channel_id": CHANNEL_ID}
    )

    assert first.status_code == 200
    assert again.json()["id"] == first.json()["id"]  # the same row, refreshed
    assert twice.status_code == 409
    assert twice.json()["code"] == "CONNECT_SESSION_CLOSED"


async def test_a_permission_left_unticked_blocks_publishing_with_a_reason(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    fake.granted = (UPLOAD_SCOPE,)

    bound = (await _connect(client, auth, fake, world.a.tenant_id)).json()

    assert bound["state"] == "PERMISSION_MISSING"
    assert bound["can_publish"] is False
    assert bound["missing_permissions"] == [READONLY_SCOPE]


@pytest.mark.parametrize(
    ("mode", "state", "reason"),
    [
        ("testing", "TEST_ONLY", "Testing"),
        ("unaudited", "CONNECTED", "private"),
        ("audited", "CONNECTED", None),
    ],
)
async def test_the_google_project_mode_decides_the_state(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
    config: list[YouTubeConfig | None],
    mode: str,
    state: str,
    reason: str | None,
) -> None:
    config[0] = _config(mode)

    bound = (await _connect(client, auth, fake, world.a.tenant_id)).json()

    assert bound["state"] == state
    assert bound["can_publish"] is True
    if reason is None:
        assert bound["state_reason"] is None
    else:
        assert reason in bound["state_reason"]


async def test_a_channel_cannot_be_connected_in_two_tenants(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    in_a = await _connect(client, auth, fake, world.a.tenant_id)

    in_b = await _connect(client, auth, fake, world.b.tenant_id, sub="admin-b")
    await client.post(
        f"{API}/channel-accounts/{in_a.json()['id']}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )
    after_disconnect = await _connect(client, auth, fake, world.b.tenant_id, sub="admin-b")

    assert in_b.status_code == 409
    assert in_b.json()["code"] == "ACCOUNT_IN_USE_ELSEWHERE"
    assert str(world.a.tenant_id) not in in_b.text
    assert after_disconnect.status_code == 200, after_disconnect.text


async def test_the_tenant_account_limit_applies(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    await limits(connection, world.a.tenant_id, max_connected_accounts=3)  # 3 Meta accounts

    refused = await _connect(client, auth, fake, world.a.tenant_id)

    assert refused.status_code == 409
    assert refused.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert await _youtube_rows(connection, world.a.tenant_id) == 0


async def test_disconnect_revokes_the_google_grant_and_forgets_the_token(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    refresh = next(iter(fake.refresh_tokens))
    url = f"{API}/channel-accounts/{account_id}/disconnect"

    other_tenant = await client.post(url, headers=auth("admin-b", world.b.tenant_id))
    first = await client.post(url, headers=auth("admin-a", world.a.tenant_id))
    again = await client.post(url, headers=auth("admin-a", world.a.tenant_id))

    assert other_tenant.status_code == 404
    assert first.json()["state"] == "DISCONNECTED"
    assert again.json() == first.json()
    assert fake.revoked == [refresh]
    await bind_test_tenant(connection, world.a.tenant_id)
    token = await connection.scalar(
        select(ChannelAccount.token_encrypted).where(ChannelAccount.id == UUID(account_id))
    )
    assert token is None


async def test_disconnect_still_happens_when_google_does_not_answer(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    fake.revoke_down = True

    response = await client.post(
        f"{API}/channel-accounts/{account_id}/disconnect",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert response.json()["state"] == "DISCONNECTED"
    assert fake.revoked == []


@pytest.mark.parametrize(
    ("change", "state"),
    [("revoke", "REVOKED"), ("expire", "EXPIRED"), ("unticked", "PERMISSION_MISSING")],
)
async def test_check_reports_what_google_says_now(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
    change: str,
    state: str,
) -> None:
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    if change in ("revoke", "expire"):
        fake.refresh_tokens.clear()
    if change == "expire":
        await bind_test_tenant(connection, world.a.tenant_id)
        await connection.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == UUID(account_id))
            .values(token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    if change == "unticked":
        fake.granted = (UPLOAD_SCOPE,)

    checked = await client.post(
        f"{YT}/channels/{account_id}/check", headers=auth("admin-a", world.a.tenant_id)
    )

    assert checked.status_code == 200, checked.text
    assert checked.json()["state"] == state
    assert checked.json()["can_publish"] is False
    assert checked.json()["state_reason"]


async def test_check_changes_nothing_when_google_is_down(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    fake.down = True

    checked = await client.post(
        f"{YT}/channels/{account_id}/check", headers=auth("admin-a", world.a.tenant_id)
    )
    fake.down = False
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert checked.status_code == 503
    youtube = next(a for a in listed.json()["items"] if a["channel"] == "youtube")
    assert youtube["state"] == "TEST_ONLY"


async def test_reconnect_refreshes_the_same_channel_only(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    await client.post(f"{API}/channel-accounts/{account_id}/disconnect", headers=headers)

    outcomes = []
    for user in ("google-user-2", "google-user-1"):
        started = await client.post(
            f"{YT}/channels/{account_id}/reconnect", headers=headers, json={}
        )
        url = started.json()["authorization_url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        outcomes.append(await _callback(client, state=state, code=fake.consent(url, user=user)))
    listed = await client.get(f"{API}/channel-accounts", headers=headers)

    assert outcomes[0]["youtube_connect"] == ["failed"]  # another channel's Google account
    assert outcomes[1]["youtube_connect"] == ["reconnected"]
    youtube = [a for a in listed.json()["items"] if a["channel"] == "youtube"]
    assert [(a["id"], a["state"]) for a in youtube] == [(account_id, "TEST_ONLY")]


async def test_meta_endpoints_refuse_a_youtube_channel(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    # The Meta client fails the test if it is called: a Google token must never reach Meta.
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]
    headers = auth("admin-a", world.a.tenant_id)

    check = await client.post(f"{API}/channel-accounts/{account_id}/check", headers=headers)
    reconnect = await client.post(
        f"{API}/channel-accounts/{account_id}/reconnect", headers=headers, json={}
    )
    youtube_check_on_meta = await client.post(f"{YT}/channels/{social.a_fb}/check", headers=headers)

    assert check.status_code == 409
    assert check.json()["code"] == "ACCOUNT_CHANNEL_MISMATCH"
    assert reconnect.status_code == 409
    assert youtube_check_on_meta.status_code == 404


async def test_connecting_answers_501_until_google_is_configured(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    social: SocialWorld,
    config: list[YouTubeConfig | None],
) -> None:
    config[0] = None

    started = await client.post(
        f"{YT}/connect", headers=auth("admin-a", world.a.tenant_id), json={}
    )
    listed = await client.get(f"{API}/channel-accounts", headers=auth("admin-a", world.a.tenant_id))

    assert started.status_code == 501
    assert listed.status_code == 200


async def test_the_capability_registry_shows_video_and_shorts_as_built(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    social: SocialWorld,
) -> None:
    account_id = (await _connect(client, auth, fake, world.a.tenant_id)).json()["id"]

    response = await client.get(
        f"{API}/channel-accounts/{account_id}/capabilities",
        headers=auth("admin-a", world.a.tenant_id),
    )

    body = response.json()
    assert body["availability"] == "test_only"
    assert body["capability_stale"] is False
    assert body["publishable_content_types"] == ["video", "short_video"]


async def test_publishing_to_a_youtube_channel_goes_through_the_publish_gate(
    api_a: Api, world: World, fake: FakeYouTube
) -> None:
    account_id = UUID(
        (await _connect(api_a.client, api_a.auth, fake, world.a.tenant_id)).json()["id"]
    )
    await api_a.team("Brand Video", [account_id], ["publisher-a"], "publish")

    def check(content_type: str) -> dict[str, object]:
        return {
            "account_id": str(account_id),
            "content_type": content_type,
            "study_id": str(world.a.study_id),
        }

    video = await api_a.client.post(
        f"{API}/publish-checks", headers=api_a.headers("publisher-a"), json=check("video")
    )
    image = await api_a.client.post(
        f"{API}/publish-checks", headers=api_a.headers("publisher-a"), json=check("image")
    )

    assert video.json()["allowed"] is True, video.text
    assert image.json()["allowed"] is False
    assert image.json()["reason"] == "CONTENT_TYPE_NOT_AVAILABLE"


# ---- the pre-upload check the NRC-14 worker calls (worker role)


async def _connected(
    client: httpx.AsyncClient, auth: AuthHeaders, fake: FakeYouTube, world: World
) -> UUID:
    response = await _connect(client, auth, fake, world.a.tenant_id)
    assert response.status_code == 200, response.text
    return UUID(response.json()["id"])


async def test_the_worker_gets_a_fresh_token_and_the_privacy_it_may_use(
    client: httpx.AsyncClient,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    http: httpx.AsyncClient,
    social: SocialWorld,
) -> None:
    account_id = await _connected(client, auth, fake, world)

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await load_publish_target(
            db, world.a.tenant_id, account_id, _config(), fake.api(http)
        )
        audited = await load_publish_target(
            db, world.a.tenant_id, account_id, _config("audited"), fake.api(http)
        )

    assert target.channel_id == CHANNEL_ID
    assert target.access_token.get_secret_value() in fake.access_tokens
    assert target.access_token.get_secret_value() not in repr(target)
    assert target.allowed_privacy == frozenset({PrivacyStatus.PRIVATE})
    assert audited.allowed_privacy == frozenset(PrivacyStatus)


async def test_the_worker_refuses_another_tenants_channel(
    client: httpx.AsyncClient,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    http: httpx.AsyncClient,
    social: SocialWorld,
) -> None:
    account_id = await _connected(client, auth, fake, world)

    async with sessions() as db:
        await bind_tenant(db, world.b.tenant_id)
        with pytest.raises(NotFoundError):
            await load_publish_target(db, world.b.tenant_id, account_id, _config(), fake.api(http))
        with pytest.raises(NotFoundError):
            # Bound to B but naming A: the explicit filter and RLS both refuse it.
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), fake.api(http))


async def test_the_worker_marks_a_revoked_channel_and_refuses_it(
    client: httpx.AsyncClient,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    http: httpx.AsyncClient,
    social: SocialWorld,
) -> None:
    account_id = await _connected(client, auth, fake, world)
    fake.refresh_tokens.clear()  # the owner removed the app in their Google account

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), fake.api(http))
        again_state = await db.scalar(
            select(ChannelAccount.state).where(ChannelAccount.id == account_id)
        )
        with pytest.raises(AccountNotPublishableError) as again:
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), fake.api(http))

    assert refused.value.details == {"reason": "REVOKED"}
    assert again_state == "REVOKED"
    assert again.value.details == {"reason": "REVOKED"}


async def test_the_worker_refuses_a_channel_missing_a_scope(
    client: httpx.AsyncClient,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    fake: FakeYouTube,
    http: httpx.AsyncClient,
    social: SocialWorld,
) -> None:
    account_id = await _connected(client, auth, fake, world)
    fake.granted = (READONLY_SCOPE,)  # upload permission removed since the last check

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, _config(), fake.api(http))

    assert refused.value.details == {"reason": "permission_missing", "missing": [UPLOAD_SCOPE]}
    assert set(REQUESTED_SCOPES) == {UPLOAD_SCOPE, READONLY_SCOPE}


# ---- table isolation and grants


async def test_sign_ins_are_isolated_per_tenant_and_hidden_from_the_worker(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    social: SocialWorld,
) -> None:
    await _start(client, auth, world.a.tenant_id)
    count = text("SELECT count(*) FROM youtube_connect_sessions")

    await bind_test_tenant(connection, world.a.tenant_id)
    in_a = await connection.scalar(count)
    await bind_test_tenant(connection, world.b.tenant_id)
    in_b = await connection.scalar(count)
    await connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    unbound = await connection.scalar(count)
    await as_role(connection, "marketing_worker")
    with pytest.raises(DBAPIError, match="permission denied for table youtube_connect_sessions"):
        await connection.scalar(count)

    assert (in_a, in_b, unbound) == (1, 0, 0)


async def test_the_one_tenant_rule_is_a_partial_unique_index(connection: AsyncConnection) -> None:
    definition = await connection.scalar(
        text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_channel_accounts_youtube_active'"
        )
    )

    assert "UNIQUE INDEX" in str(definition)
    assert "(provider_account_id)" in str(definition)
    assert "'youtube'" in str(definition)
    assert "'DISCONNECTED'" in str(definition)
