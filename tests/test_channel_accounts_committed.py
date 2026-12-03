# Reconnect, disconnect and check against committed data, through the app's own sessions (no
# shared test transaction or savepoints). Meta is faked; nothing here calls the real Graph API.

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.crypto import TokenCipher
from app.db.base import Base
from app.main import create_app
from app.models import ChannelAccount
from app.services import channel_accounts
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
# Bounds for the race tests: how long a request may take to queue behind another's lock, and
# how often the database is asked whether it has.
RACE_WAIT_SECONDS = 15
LOCK_WAIT_POLL_SECONDS = 0.02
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
            # Children before parents.
            for table in reversed(Base.metadata.sorted_tables):
                if table.name != "tenants" and "tenant_id" not in table.c:
                    # Not tenant data (provider_spend, storage_cleanup_cursors).
                    continue
                column = table.c.id if table.name == "tenants" else table.c.tenant_id
                await db.execute(table.delete().where(column == seeded.tenant_id))
            await db.commit()
        await engine.dispose()


@pytest.fixture
def meta_graph() -> FakeGraph:
    return FakeGraph()


@pytest.fixture
async def http(
    signing_key: RSAPrivateKey, meta_graph: FakeGraph
) -> AsyncIterator[httpx.AsyncClient]:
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
    app.dependency_overrides[get_meta_graph] = lambda: meta_graph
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
    meta_graph: FakeGraph,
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
    assert meta_graph.debug_calls == 0


async def _until_waiting_or_done(test_env: IntegrationEnv, other: asyncio.Task[Any]) -> bool:
    # True once a session on this test database is blocked on a lock (the other request queued
    # behind the one paused here); False if the other request finished without ever waiting.
    # A lock wait in another session has no event to await, so this polls, bounded above.
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with asyncio.timeout(RACE_WAIT_SECONDS), engine.connect() as conn:
            while not other.done():
                waiting = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
                        " WHERE NOT l.granted AND a.datname = current_database()"
                    )
                )
                if waiting:
                    return True
                await asyncio.sleep(LOCK_WAIT_POLL_SECONDS)
            return False
    finally:
        await engine.dispose()


def _pause_after_account_lock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    disconnect: bool,
    meanwhile: Callable[[], Awaitable[None]],
) -> None:
    # Runs `meanwhile` once, inside the disconnect (or the reconnect start) right after it has
    # read and locked the account, before it writes anything else.
    real = channel_accounts._account
    fired: list[bool] = []

    async def paused(
        db: AsyncSession, ctx: Any, account_id: UUID, *, lock: bool = False, share: bool = False
    ) -> ChannelAccount:
        account = await real(db, ctx, account_id, lock=lock, share=share)
        if not fired and lock is disconnect:
            fired.append(True)
            await meanwhile()
        return account

    monkeypatch.setattr(channel_accounts, "_account", paused)


async def _session_status(test_env: IntegrationEnv, connection_id: str) -> tuple[str, str | None]:
    # As the table owner, outside RLS.
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, error_code FROM meta_connect_sessions WHERE id = :id"),
                {"id": UUID(connection_id)},
            )
        ).one()
    await engine.dispose()
    return str(row.status), row.error_code


async def test_a_disconnect_during_a_reconnect_start_closes_that_reconnect(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reconnect start has read the account and is about to record its session when the
    # disconnect arrives. The disconnect must wait for it and then close it: otherwise the
    # session commits after the disconnect and its login brings the account back.
    headers = AuthHeaders(signing_key)(ADMIN, tenant.tenant_id)
    account_id = await _connected_page_id(http, headers)
    disconnects: list[asyncio.Task[httpx.Response]] = []
    waited: list[bool] = []

    async def disconnect_now() -> None:
        disconnects.append(
            asyncio.create_task(
                http.post(
                    f"/v1/marketing/channel-accounts/{account_id}/disconnect", headers=headers
                )
            )
        )
        waited.append(await _until_waiting_or_done(test_env, disconnects[0]))

    _pause_after_account_lock(monkeypatch, disconnect=False, meanwhile=disconnect_now)
    connection_id, state = await _reconnect(http, headers, account_id)
    async with asyncio.timeout(RACE_WAIT_SECONDS):
        disconnected = await disconnects[0]

    late = await _callback(http, state)
    listed = await http.get("/v1/marketing/channel-accounts", headers=headers)

    assert disconnected.status_code == 200, disconnected.text
    assert await _session_status(test_env, connection_id) == ("FAILED", "account_disconnected")
    assert late == {"meta_connect": ["failed"], "reason": ["invalid_state"]}
    assert listed.json()["items"][0]["state"] == "DISCONNECTED"
    assert await _stored_token(test_env, account_id) is None
    assert waited == [True]


async def test_a_reconnect_started_during_a_disconnect_starts_after_it(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The disconnect holds the account when the reconnect start arrives. The start waits for
    # the disconnect to commit, so its session is a new one after the disconnect, and that
    # login may connect the account again (as a reconnect started later always could).
    headers = AuthHeaders(signing_key)(ADMIN, tenant.tenant_id)
    account_id = await _connected_page_id(http, headers)
    starts: list[asyncio.Task[httpx.Response]] = []
    waited: list[bool] = []

    async def reconnect_now() -> None:
        starts.append(
            asyncio.create_task(
                http.post(
                    f"/v1/marketing/channel-accounts/{account_id}/reconnect",
                    headers=headers,
                    json={"return_path": "/a"},
                )
            )
        )
        waited.append(await _until_waiting_or_done(test_env, starts[0]))

    _pause_after_account_lock(monkeypatch, disconnect=True, meanwhile=reconnect_now)
    disconnected = await http.post(
        f"/v1/marketing/channel-accounts/{account_id}/disconnect", headers=headers
    )
    async with asyncio.timeout(RACE_WAIT_SECONDS):
        started = await starts[0]

    assert waited == [True]
    assert disconnected.json()["state"] == "DISCONNECTED"
    assert await _session_status(test_env, started.json()["connection_id"]) == (
        "WAITING_FOR_META",
        None,
    )
    fresh = await _callback(http, _state(started))
    after = (await http.get("/v1/marketing/channel-accounts", headers=headers)).json()["items"]
    assert fresh["meta_connect"] == ["reconnected"]
    assert (after[0]["state"], after[0]["disconnected_at"]) == ("TEST_ONLY", None)


async def test_a_callback_during_a_disconnect_waits_and_then_fails_without_deadlock(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reconnect started earlier comes back from Meta while the disconnect holds the account.
    # The callback waits for the account before it takes its session, so the disconnect closes
    # the session first and the callback then finds it closed. Taking the session first would
    # deadlock with the disconnect.
    headers = AuthHeaders(signing_key)(ADMIN, tenant.tenant_id)
    account_id = await _connected_page_id(http, headers)
    connection_id, state = await _reconnect(http, headers, account_id)
    callbacks: list[asyncio.Task[httpx.Response]] = []
    waited: list[bool] = []

    async def callback_now() -> None:
        callbacks.append(
            asyncio.create_task(http.get(CALLBACK, params={"state": state, "code": "good-code"}))
        )
        waited.append(await _until_waiting_or_done(test_env, callbacks[0]))

    _pause_after_account_lock(monkeypatch, disconnect=True, meanwhile=callback_now)
    disconnected = await http.post(
        f"/v1/marketing/channel-accounts/{account_id}/disconnect", headers=headers
    )
    async with asyncio.timeout(RACE_WAIT_SECONDS):
        late = await callbacks[0]

    assert waited == [True]
    assert disconnected.status_code == 200, disconnected.text
    assert late.status_code == 303, late.text
    assert parse_qs(urlsplit(late.headers["location"]).query) == {
        "meta_connect": ["failed"],
        "reason": ["invalid_state"],
    }
    assert await _session_status(test_env, connection_id) == ("FAILED", "account_disconnected")
    assert await _stored_token(test_env, account_id) is None
