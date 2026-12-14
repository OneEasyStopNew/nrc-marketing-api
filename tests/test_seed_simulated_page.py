# The demo fallback's simulated Facebook Page (NRC-49) and its Instagram account: only where the
# simulator is allowed, clearly named, sealed like a real token, and created once.

from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.core.crypto import TokenCipher
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_accounts import decrypt_account_token
from scripts.seed_simulated_page import (
    PLACEHOLDER_TOKEN,
    SIMULATED_PAGE_ID,
    SimulatedPageRefusedError,
    seed_simulated_instagram,
    seed_simulated_page,
)
from tests.conftest import World, owner_session

KEY = SecretStr("k1:" + "B" * 43 + "=")


def _settings(**changes: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "demo",
        "publishing_mode": "simulator",
        "token_encryption_key": KEY,
        **changes,
    }
    return get_settings().model_copy(update=values)


async def test_a_simulated_page_is_labelled_sealed_and_created_once(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        account, created = await seed_simulated_page(db, _settings(), tenant, by="ops-demo")
        again, created_again = await seed_simulated_page(db, _settings(), tenant, by="ops-demo")

    assert (created, created_again) == (True, False)
    assert again.id == account.id
    assert account.name == "Demo Clinic Page (SIMULATED)"
    assert account.state_reason is not None
    assert account.state_reason.startswith("SIMULATED Page for the demo fallback")
    assert (account.channel, account.state) == (AccountChannel.FACEBOOK, AccountState.CONNECTED)
    assert account.page_id.startswith("9000")
    token = decrypt_account_token(TokenCipher(KEY), account)
    assert token.get_secret_value() == PLACEHOLDER_TOKEN


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"app_env": "staging"}, "APP_ENV=local or demo"),
        ({"publishing_mode": "live"}, "PUBLISHING_MODE=simulator"),
        ({"token_encryption_key": None}, "TOKEN_ENCRYPTION_KEY is required"),
    ],
)
async def test_a_simulated_page_is_refused_outside_the_demo_fallback(
    connection: AsyncConnection, world: World, changes: dict[str, object], message: str
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedPageRefusedError, match=message):
            await seed_simulated_page(db, _settings(**changes), world.a.tenant_id, by="ops")


async def test_an_unknown_tenant_is_refused(connection: AsyncConnection, world: World) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedPageRefusedError, match="no tenant with id"):
            await seed_simulated_page(db, _settings(), uuid4(), by="ops")


async def test_a_simulated_instagram_account_is_linked_to_the_page_sealed_and_created_once(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        page, _ = await seed_simulated_page(db, _settings(), tenant, by="ops-demo")
        account, created = await seed_simulated_instagram(db, _settings(), tenant, by="ops-demo")
        again, created_again = await seed_simulated_instagram(
            db, _settings(), tenant, by="ops-demo"
        )

    assert (created, created_again) == (True, False)
    assert again.id == account.id
    assert account.id != page.id
    assert account.name == "Demo Clinic Instagram (SIMULATED)"
    assert account.state_reason is not None
    assert account.state_reason.startswith("SIMULATED Instagram account for the demo fallback")
    assert (account.channel, account.state) == (AccountChannel.INSTAGRAM, AccountState.CONNECTED)
    assert account.page_id == SIMULATED_PAGE_ID == page.provider_account_id
    assert account.provider_account_id.startswith("9000")
    assert "instagram_content_publish" in account.granted_scopes
    token = decrypt_account_token(TokenCipher(KEY), account)
    assert token.get_secret_value() == PLACEHOLDER_TOKEN


async def test_a_simulated_instagram_account_needs_the_simulated_page(
    connection: AsyncConnection, world: World
) -> None:
    settings = _settings()
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedPageRefusedError, match="has no simulated Page"):
            await seed_simulated_instagram(db, settings, world.a.tenant_id, by="ops")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"app_env": "staging"}, "APP_ENV=local or demo"),
        ({"app_env": "production"}, "APP_ENV=local or demo"),
        ({"publishing_mode": "live"}, "PUBLISHING_MODE=simulator"),
        ({"publishing_mode": "off"}, "PUBLISHING_MODE=simulator"),
        ({"token_encryption_key": None}, "TOKEN_ENCRYPTION_KEY is required"),
    ],
)
async def test_a_simulated_instagram_account_is_refused_outside_the_demo_fallback(
    connection: AsyncConnection, world: World, changes: dict[str, object], message: str
) -> None:
    settings = _settings(**changes)
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedPageRefusedError, match=message):
            await seed_simulated_instagram(db, settings, world.a.tenant_id, by="ops")
