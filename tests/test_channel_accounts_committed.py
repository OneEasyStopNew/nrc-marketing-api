# Reconnect, disconnect and check against committed data, through the app's own sessions (no
# shared test transaction or savepoints). Meta is faked; nothing here calls the real Graph API.

import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.crypto import TokenCipher
from app.db.base import Base
from app.main import create_app
from app.models import ChannelAccount
from app.services.channel_accounts import MetaConfig
from app.services.meta_graph import (
    REQUESTED_SCOPES,
    MetaInstagram,
    MetaPage,
    TokenInfo,
    UserToken,
)
from tests.conftest import AuthHeaders, IntegrationEnv, SeededTenant, StaticKeys, seed_tenant

KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/meta/oauth/callback"
ADMIN = "admin-committed"
PAGE = MetaPage(
    id="1001",
    name="Synthetic Research Clinic",
    access_token=SecretStr("page-token-SECRET-1"),
    tasks=frozenset({"CREATE_CONTENT"}),
    instagram=MetaInstagram(id="1789", username="synthetic.clinic", name="Synthetic Clinic"),
)


@dataclass
class FakeGraph:
    # Every login succeeds and sees PAGE; debug_token counts calls so a test can tell whether
    # Meta was asked at all.
    debug_calls: int = 0

    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken:
        return UserToken(SecretStr("short-lived"), None)

    async def long_lived_token(self, token: SecretStr) -> UserToken:
        return UserToken(SecretStr("user-token-SECRET-1"), None)

    async def me(self, token: SecretStr) -> str:
        return "meta-user-1"

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]:
        return frozenset(REQUESTED_SCOPES)

    async def pages(self, token: SecretStr) -> list[MetaPage]:
        return [PAGE]

    async def debug_token(self, token: SecretStr) -> TokenInfo:
        self.debug_calls += 1
        return TokenInfo(is_valid=True, expires_at=None, scopes=frozenset(REQUESTED_SCOPES))


@pytest.fixture
async def tenant(test_env: IntegrationEnv) -> AsyncIterator[SeededTenant]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with AsyncSession(engine, expire_on_commit=False) as db:
        seeded = await seed_tenant(
            db, name="Meta accounts tenant", members={ADMIN: ["admin"]}, with_policy=False
        )
        await db.commit()
    try:
        yield seeded
    finally:
        async with AsyncSession(engine) as db:
            # Children before parents; every table except tenants carries tenant_id.
            for table in reversed(Base.metadata.sorted_tables):
                if table.name == "provider_spend":
                    continue
                column = table.c.id if table.name == "tenants" else table.c.tenant_id
                await db.execute(table.delete().where(column == seeded.tenant_id))
            await db.commit()
        await engine.dispose()


@pytest.fixture
def graph() -> FakeGraph:
    return FakeGraph()


@pytest.fixture
async def http(signing_key: RSAPrivateKey, graph: FakeGraph) -> AsyncIterator[httpx.AsyncClient]:
    config = MetaConfig(
        app_id="123456789",
        redirect_uri=f"https://api.example.org{CALLBACK}",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode="development",
        cipher=TokenCipher(SecretStr(KEY)),
    )
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    app.dependency_overrides[get_meta_config] = lambda: config
    app.dependency_overrides[get_meta_graph] = lambda: graph
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


def _state(started: httpx.Response) -> str:
    assert started.status_code == 201, started.text
    url = urlsplit(str(started.json()["authorization_url"]))
    return parse_qs(url.query)["state"][0]


async def _callback(http: httpx.AsyncClient, state: str) -> dict[str, list[str]]:
    response = await http.get(CALLBACK, params={"state": state, "code": "good-code"})
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)


async def _connected_page_id(http: httpx.AsyncClient, headers: dict[str, str]) -> str:
    started = await http.post(
        "/v1/marketing/integrations/meta/connect", headers=headers, json={"return_path": "/a"}
    )
    await _callback(http, _state(started))
    bound = await http.post(
        f"/v1/marketing/integrations/meta/connections/{started.json()['connection_id']}/accounts",
        headers=headers,
        json={"accounts": [{"channel": "facebook", "provider_account_id": PAGE.id}]},
    )
    assert bound.status_code == 200, bound.text
    return str(bound.json()["items"][0]["id"])


async def _reconnect(
    http: httpx.AsyncClient, headers: dict[str, str], account_id: str
) -> tuple[str, str]:
    started = await http.post(
        f"/v1/marketing/channel-accounts/{account_id}/reconnect",
        headers=headers,
        json={"return_path": "/a"},
    )
    return str(started.json()["connection_id"]), _state(started)


async def _stored_token(test_env: IntegrationEnv, account_id: str) -> str | None:
    # As the table owner, outside RLS.
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with AsyncSession(engine) as db:
        token = await db.scalar(
            select(ChannelAccount.token_encrypted).where(ChannelAccount.id == UUID(account_id))
        )
    await engine.dispose()
    return token


async def test_a_reconnect_started_before_a_disconnect_cannot_undo_it(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
) -> None:
    headers = AuthHeaders(signing_key)(ADMIN, tenant.tenant_id)
    account_id = await _connected_page_id(http, headers)
    stale_id, stale = await _reconnect(http, headers, account_id)
    disconnected = await http.post(
        f"/v1/marketing/channel-accounts/{account_id}/disconnect", headers=headers
    )

    late = await _callback(http, stale)
    listed = await http.get("/v1/marketing/channel-accounts", headers=headers)
    closed = await http.get(
        f"/v1/marketing/integrations/meta/connections/{stale_id}", headers=headers
    )

    assert late == {"meta_connect": ["failed"], "reason": ["invalid_state"]}
    assert (closed.json()["status"], closed.json()["error_code"]) == (
        "FAILED",
        "account_disconnected",
    )
    assert listed.json()["items"] == [disconnected.json()]
    assert listed.json()["items"][0]["state"] == "DISCONNECTED"
    assert await _stored_token(test_env, account_id) is None

    # A reconnect started after the disconnect still works.
    _, fresh_state = await _reconnect(http, headers, account_id)
    fresh = await _callback(http, fresh_state)
    after = (await http.get("/v1/marketing/channel-accounts", headers=headers)).json()["items"]

    assert fresh["meta_connect"] == ["reconnected"]
    assert after[0]["state"] == "TEST_ONLY"
    assert after[0]["disconnected_at"] is None
    assert await _stored_token(test_env, account_id) is not None


async def test_check_after_disconnect_answers_disconnected_without_asking_meta(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    graph: FakeGraph,
) -> None:
    headers = AuthHeaders(signing_key)(ADMIN, tenant.tenant_id)
    account_id = await _connected_page_id(http, headers)
    disconnected = await http.post(
        f"/v1/marketing/channel-accounts/{account_id}/disconnect", headers=headers
    )

    checked = await http.post(f"/v1/marketing/channel-accounts/{account_id}/check", headers=headers)

    assert checked.status_code == 200, checked.text
    assert checked.json() == disconnected.json()
    assert checked.json()["state"] == "DISCONNECTED"
    assert checked.json()["can_publish"] is False
    assert graph.debug_calls == 0
