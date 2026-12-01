"""Shared setup for the NRC-35 tests: config, the SIMULATED TikTok and API shortcuts."""

import base64
from collections.abc import AsyncIterator
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.core.crypto import TokenCipher
from app.services.tiktok_accounts import TikTokConfig
from app.services.tiktok_api import HttpTikTokApi
from tests.conftest import AuthHeaders
from tests.fake_tiktok import API_BASE, VERIFIED_PREFIX, FakeTikTok

API = "/v1/marketing"
KEY = "k1:" + base64.b64encode(b"5" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/tiktok/oauth/callback"
REDIRECT = f"https://api.example.org{CALLBACK}"
CLIENT_KEY = "simulated-client"


def tiktok_config(
    *, audited: bool = False, prefixes: tuple[str, ...] = (VERIFIED_PREFIX,)
) -> TikTokConfig:
    return TikTokConfig(
        client_key=CLIENT_KEY,
        redirect_uri=REDIRECT,
        auth_base_url="https://www.tiktok.com",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        audited=audited,
        verified_url_prefixes=prefixes,
        cipher=TokenCipher(SecretStr(KEY)),
    )


async def http_api(fake: FakeTikTok) -> AsyncIterator[HttpTikTokApi]:
    # The real client, answered by the SIMULATED TikTok.
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        yield HttpTikTokApi(
            http,
            api_base_url=API_BASE,
            client_key=CLIENT_KEY,
            client_secret=SecretStr("simulated-client-secret"),
        )


async def start(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    sub: str = "admin-a",
    *,
    reconnect: str | None = None,
) -> tuple[str, str]:
    path = (
        f"{API}/integrations/tiktok/accounts/{reconnect}/reconnect"
        if reconnect
        else f"{API}/integrations/tiktok/connect"
    )
    response = await client.post(path, headers=auth(sub, tenant), json={"return_path": "/accounts"})
    assert response.status_code == 201, response.text
    url = urlsplit(response.json()["authorization_url"])
    return response.json()["connection_id"], parse_qs(url.query)["state"][0]


async def callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    assert response.headers["cache-control"] == "no-store"
    return parse_qs(urlsplit(location).query)


async def connect(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    *,
    code: str = "good-code",
    sub: str = "admin-a",
) -> httpx.Response:
    connection_id, state = await start(client, auth, tenant, sub)
    landing = await callback(client, state=state, code=code)
    assert landing["tiktok_connect"] == ["confirm_account"], landing
    return await client.post(
        f"{API}/integrations/tiktok/connections/{connection_id}/confirm",
        headers=auth(sub, tenant),
    )
