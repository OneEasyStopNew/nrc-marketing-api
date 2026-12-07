"""Shared fake Meta and login helpers for the Meta connect tests (NRC-13, NRC-51).

Meta is faked: nothing here calls the real Graph API. Tokens are placeholders.
"""

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.crypto import TokenCipher
from app.services.channel_accounts import MetaConfig
from app.services.meta_graph import (
    REQUESTED_SCOPES,
    MetaGraphError,
    MetaInstagram,
    MetaPage,
    TokenInfo,
    UserToken,
)
from tests.conftest import AuthHeaders, World

KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/meta/oauth/callback"
USER_TOKEN = "user-token-SECRET-1"  # noqa: S105 (fake)
PAGE_TOKEN = "page-token-SECRET-1"  # noqa: S105 (fake)
ALL_SCOPES = frozenset(REQUESTED_SCOPES)
PAGE = MetaPage(
    id="1001",
    name="Synthetic Research Clinic",
    access_token=SecretStr(PAGE_TOKEN),
    tasks=frozenset({"CREATE_CONTENT", "MODERATE"}),
    instagram=MetaInstagram(id="1789", username="synthetic.clinic", name="Synthetic Clinic"),
)
OTHER_PAGE = MetaPage(
    id="2002",
    name="Synthetic Second Page",
    access_token=SecretStr("page-token-SECRET-2"),
    tasks=frozenset({"ANALYZE"}),
    instagram=None,
)


@dataclass
class FakeGraph:
    pages_list: list[MetaPage] = field(default_factory=lambda: [PAGE, OTHER_PAGE])
    granted: frozenset[str] = ALL_SCOPES
    token_info: TokenInfo | Exception = field(
        default_factory=lambda: TokenInfo(is_valid=True, expires_at=None, scopes=ALL_SCOPES)
    )
    codes: list[str] = field(default_factory=list)

    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken:
        self.codes.append(code)
        if code != "good-code":
            raise MetaGraphError("Invalid verification code", code=100)
        return UserToken(SecretStr("short-lived"), None)

    async def long_lived_token(self, token: SecretStr) -> UserToken:
        return UserToken(SecretStr(USER_TOKEN), None)

    async def me(self, token: SecretStr) -> str:
        return "meta-user-1"

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]:
        return self.granted

    async def pages(self, token: SecretStr) -> list[MetaPage]:
        assert token.get_secret_value() == USER_TOKEN
        return self.pages_list

    async def debug_token(self, token: SecretStr) -> TokenInfo:
        if isinstance(self.token_info, Exception):
            raise self.token_info
        return self.token_info


def _config(mode: str = "development") -> MetaConfig:
    return MetaConfig(
        app_id="123456789",
        redirect_uri=f"https://api.example.org{CALLBACK}",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode=mode,
        cipher=TokenCipher(SecretStr(KEY)),
    )


@asynccontextmanager
async def _as_owner(connection: AsyncConnection) -> AsyncIterator[None]:
    await connection.execute(text("RESET ROLE"))
    try:
        yield
    finally:
        await connection.execute(text("SET LOCAL ROLE marketing_app"))


async def _start(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> tuple[str, str]:
    response = await client.post(
        "/v1/marketing/integrations/meta/connect",
        headers=auth(sub, tenant),
        json={"return_path": "/accounts"},
    )
    assert response.status_code == 201, response.text
    url = urlsplit(response.json()["authorization_url"])
    return response.json()["connection_id"], parse_qs(url.query)["state"][0]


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
    world: World,
    picks: list[dict[str, str]] | None = None,
) -> httpx.Response:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    return await client.post(
        f"/v1/marketing/integrations/meta/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={
            "accounts": picks
            or [
                {"channel": "facebook", "provider_account_id": "1001"},
                {"channel": "instagram", "provider_account_id": "1789"},
            ]
        },
    )


async def bind_tenant_on(connection: AsyncConnection, tenant_id: UUID) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )
