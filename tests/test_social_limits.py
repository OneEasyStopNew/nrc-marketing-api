# Social limits (NRC-31): refusing additions over a configured limit with a remedy, keeping
# everything when a limit is lowered, and holding under concurrent requests. Meta is faked here
# (SIMULATED: no Graph API call is made).

import argparse
import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.crypto import TokenCipher
from app.db.session import TenantSession, bind_tenant
from app.main import create_app
from app.models import ChannelAccount, Membership
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_accounts import CAPABILITY_VERSION, MetaConfig, require_config
from app.services.meta_graph import REQUESTED_SCOPES, MetaInstagram, MetaPage, TokenInfo, UserToken
from scripts.set_social_limits import UnknownTenantError, parse_limit, set_social_limits
from tests.conftest import (
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    StaticKeys,
    World,
    owner_session,
)
from tests.social_world import API, Api, SocialWorld, limits, seed_social_world

KEY = "k1:" + base64.b64encode(b"1" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/meta/oauth/callback"
USER_TOKEN = "simulated-user-token"  # noqa: S105  # fake
PAGE = MetaPage(
    id="5001",
    name="Synthetic New Clinic",
    access_token=SecretStr("simulated-page-token"),
    tasks=frozenset({"CREATE_CONTENT"}),
    instagram=MetaInstagram(id="5789", username="synthetic.new", name="Synthetic New"),
)


@dataclass
class SimulatedMeta:
    # SIMULATED Graph API: a login that offers one Page and its Instagram account.
    pages_list: list[MetaPage] = field(default_factory=lambda: [PAGE])

    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken:
        return UserToken(SecretStr("simulated-short"), None)

    async def long_lived_token(self, token: SecretStr) -> UserToken:
        return UserToken(SecretStr(USER_TOKEN), None)

    async def me(self, token: SecretStr) -> str:
        return "simulated-meta-user"

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]:
        return frozenset(REQUESTED_SCOPES)

    async def pages(self, token: SecretStr) -> list[MetaPage]:
        return self.pages_list

    async def debug_token(self, token: SecretStr) -> TokenInfo:
        return TokenInfo(is_valid=True, expires_at=None, scopes=frozenset(REQUESTED_SCOPES))


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    config = MetaConfig(
        app_id="123456789",
        redirect_uri=f"https://api.example.org{CALLBACK}",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode="live",
        cipher=TokenCipher(SecretStr(KEY)),
    )
    meta = SimulatedMeta()
    return {get_meta_graph: lambda: meta, get_meta_config: lambda: require_config(config)}


@pytest.fixture
async def social(connection: AsyncConnection, world: World) -> SocialWorld:
    return await seed_social_world(connection, world)


@pytest.fixture
def api(client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> Api:
    return Api(client, auth, world.a.tenant_id)


async def _login(
    api: Api, path: str = "/integrations/meta/connect"
) -> tuple[str, dict[str, list[str]]]:
    started = await api.client.post(
        f"{API}{path}", headers=api.headers("admin-a"), json={"return_path": "/accounts"}
    )
    assert started.status_code == 201, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    landing = await api.client.get(CALLBACK, params={"state": state, "code": "simulated-code"})
    assert landing.status_code == 303
    return started.json()["connection_id"], parse_qs(urlsplit(landing.headers["location"]).query)


async def _bind(api: Api, connection_id: str, picks: list[tuple[str, str]]) -> httpx.Response:
    return await api.client.post(
        f"{API}/integrations/meta/connections/{connection_id}/accounts",
        headers=api.headers("admin-a"),
        json={"accounts": [{"channel": c, "provider_account_id": p} for c, p in picks]},
    )


async def test_new_connections_over_the_limit_are_refused_with_a_remedy(
    api: Api, connection: AsyncConnection, social: SocialWorld
) -> None:
    # Three accounts are connected; the limit leaves room for one more.
    await limits(connection, api.tenant_id, max_connected_accounts=4)
    connection_id, _ = await _login(api)

    both = await _bind(api, connection_id, [("facebook", "5001"), ("instagram", "5789")])
    one = await _bind(api, connection_id, [("facebook", "5001")])

    assert both.status_code == 409
    assert both.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert both.json()["details"] == {
        "limit": "max_connected_accounts",
        "configured": 4,
        "used": 3,
        "requested": 2,
        "remedy": "Disconnect an account you no longer use, or ask your account manager to raise "
        "the connected-account limit.",
    }
    assert one.status_code == 200, one.text
    assert [a["provider_account_id"] for a in one.json()["items"]] == ["5001"]


async def test_reconnecting_a_disconnected_account_counts_against_the_limit(
    api: Api, connection: AsyncConnection, social: SocialWorld
) -> None:
    connection_id, _ = await _login(api)
    bound = await _bind(api, connection_id, [("facebook", "5001")])
    account = bound.json()["items"][0]["id"]
    disconnected = await api.client.post(
        f"{API}/channel-accounts/{account}/disconnect", headers=api.headers("admin-a")
    )
    assert disconnected.status_code == 200
    await limits(connection, api.tenant_id, max_connected_accounts=3)

    _, refused = await _login(api, f"/channel-accounts/{account}/reconnect")
    await limits(connection, api.tenant_id, max_connected_accounts=4)
    _, allowed = await _login(api, f"/channel-accounts/{account}/reconnect")

    assert refused["meta_connect"] == ["failed"]
    session = await api.client.get(
        f"{API}/integrations/meta/connections/{refused['meta_connection'][0]}",
        headers=api.headers("admin-a"),
    )
    assert session.json()["error_code"] == "account_limit_reached"
    assert allowed["meta_connect"] == ["reconnected"]


async def test_lowering_limits_keeps_everything_and_reports_the_overage(
    api: Api, connection: AsyncConnection, social: SocialWorld
) -> None:
    north = await api.new_set("Brand North")
    await api.new_set("Brand South")
    for account in (social.a_fb, social.a_fb2):
        assert (await api.put_account(north, account)).status_code == 200
    await limits(
        connection,
        api.tenant_id,
        max_connected_accounts=1,
        max_social_sets=1,
        max_accounts_per_set=1,
    )

    report = await api.client.get(f"{API}/social-limits", headers=api.headers("admin-a"))
    third_set = await api.client.post(
        f"{API}/social-sets", headers=api.headers("admin-a"), json={"name": "Brand East"}
    )
    third_account = await api.put_account(north, social.a_ig)
    listed = await api.client.get(
        f"{API}/social-sets/{north}/accounts", headers=api.headers("admin-a")
    )

    body = report.json()
    assert body["limits"] == {
        "max_connected_accounts": 1,
        "max_social_sets": 1,
        "max_accounts_per_set": 1,
    }
    assert body["usage"] == {"connected_accounts": 3, "social_sets": 2}
    assert [
        (o["limit"], o["used"], o["over_by"], o["social_set_id"]) for o in body["overages"]
    ] == [
        ("max_connected_accounts", 3, 2, None),
        ("max_social_sets", 2, 1, None),
        ("max_accounts_per_set", 2, 1, north),
    ]
    assert all(o["remedy"] for o in body["overages"])
    assert third_set.json()["code"] == "SOCIAL_LIMIT_REACHED"
    assert third_account.json()["details"]["social_set_id"] == north
    # Nothing was removed: both accounts are still in the set and still connected.
    assert {a["id"] for a in listed.json()["items"]} == {str(social.a_fb), str(social.a_fb2)}
    assert {a["state"] for a in listed.json()["items"]} == {"CONNECTED"}


async def test_no_limits_configured_means_no_overage(api: Api, social: SocialWorld) -> None:
    report = await api.client.get(f"{API}/social-limits", headers=api.headers("admin-a"))

    assert report.json()["limits"] == {
        "max_connected_accounts": None,
        "max_social_sets": None,
        "max_accounts_per_set": None,
    }
    assert report.json()["overages"] == []


async def test_concurrent_additions_cannot_pass_a_limit(
    committed_tenant: SeededTenant, signing_key: RSAPrivateKey, test_env: IntegrationEnv
) -> None:
    tenant_id = committed_tenant.tenant_id
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    accounts = [uuid4(), uuid4()]
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            await bind_tenant(db, tenant_id)
            db.add(Membership(tenant_id=tenant_id, user_sub="admin-r", roles=["admin"]))
            db.add_all(
                ChannelAccount(
                    id=account,
                    tenant_id=tenant_id,
                    channel=AccountChannel.FACEBOOK,
                    provider_account_id=str(9000 + n),
                    page_id=str(9000 + n),
                    name=f"Synthetic Race Page {n}",
                    state=AccountState.CONNECTED,
                    capability_version=CAPABILITY_VERSION,
                    connected_by="admin-r",
                    connected_at=datetime(2026, 11, 30, tzinfo=UTC),
                )
                for n, account in enumerate(accounts)
            )
            await db.flush()
            await set_social_limits(
                db, tenant_id, {"max_social_sets": 1, "max_accounts_per_set": 1}, updated_by="ops"
            )
            await db.commit()
    finally:
        await engine.dispose()
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    headers = AuthHeaders(signing_key)("admin-r", tenant_id)

    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        async with asyncio.TaskGroup() as group:
            creates = [
                group.create_task(
                    http.post(f"{API}/social-sets", headers=headers, json={"name": f"Race {n}"})
                )
                for n in range(4)
            ]
        created = [task.result() for task in creates if task.result().status_code == 201]
        assert len(created) == 1
        set_id = created[0].json()["id"]
        async with asyncio.TaskGroup() as group:
            puts = [
                group.create_task(
                    http.put(f"{API}/social-sets/{set_id}/accounts/{account}", headers=headers)
                )
                for account in accounts
            ]

    assert sorted(task.result().status_code for task in creates) == [201, 409, 409, 409]
    assert sorted(task.result().status_code for task in puts) == [200, 409]


def test_limit_values_are_whole_numbers_or_none() -> None:
    assert parse_limit("none") is None
    assert parse_limit(" NONE ") is None
    assert parse_limit("0") == 0
    assert parse_limit("12") == 12
    for bad in ("-1", "1.5", "ten", ""):
        with pytest.raises(argparse.ArgumentTypeError, match=r"limit|whole number"):
            parse_limit(bad)


async def test_setting_one_limit_keeps_the_others(
    connection: AsyncConnection, world: World
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        await set_social_limits(
            db,
            world.a.tenant_id,
            {"max_social_sets": 3, "max_accounts_per_set": 5},
            updated_by="ops",
        )
        row = await set_social_limits(
            db, world.a.tenant_id, {"max_social_sets": None}, updated_by="ops-2"
        )

        with pytest.raises(UnknownTenantError, match="no tenant"):
            await set_social_limits(db, uuid4(), {"max_social_sets": 1}, updated_by="ops")

    assert (row.max_social_sets, row.max_accounts_per_set, row.max_connected_accounts) == (
        None,
        5,
        None,
    )
    assert row.updated_by == "ops-2"
