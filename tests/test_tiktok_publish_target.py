# The check right before a TikTok send (NRC-35): load_publish_target refuses accounts that are
# not usable now and reads fresh creator options. TikTok is SIMULATED (tests/fake_tiktok.py).

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import AccountNotPublishableError, NotFoundError, WrongChannelError
from app.db.session import bind_tenant
from app.models import ChannelAccount, TikTokAccountProfile
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_capabilities import tiktok as tiktok_record
from app.services.tiktok_accounts import (
    TokenPair,
    account_token_context,
    load_publish_target,
    mark_access_lost,
    seal,
)
from app.services.tiktok_api import HttpTikTokApi
from tests.conftest import World, app_session, bind_test_tenant, owner_session
from tests.fake_tiktok import Creator, FakeTikTok
from tests.social_world import add_account
from tests.tiktok_support import REDIRECT, http_api, tiktok_config

OPEN_ID = "open-id-clinic-1"
CONFIG = tiktok_config()


@pytest.fixture
def fake() -> FakeTikTok:
    tiktok = FakeTikTok()
    tiktok.add_creator(Creator(OPEN_ID, "Synthetic Clinic", "synthetic.clinic"))
    return tiktok


@pytest.fixture
async def api(fake: FakeTikTok) -> AsyncIterator[HttpTikTokApi]:
    async for client in http_api(fake):
        yield client


async def _tiktok_account(
    connection: AsyncConnection,
    api: HttpTikTokApi,
    tenant_id: UUID,
    *,
    state: AccountState = AccountState.TEST_ONLY,
    scopes: tuple[str, ...] = ("user.info.basic", "video.publish", "video.upload"),
    expires_in: timedelta = timedelta(hours=2),
) -> UUID:
    tokens = await api.exchange_code("good-code", REDIRECT)
    account_id = uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            ChannelAccount(
                id=account_id,
                tenant_id=tenant_id,
                channel=AccountChannel.TIKTOK,
                provider_account_id=OPEN_ID,
                page_id=OPEN_ID,
                name="Synthetic Clinic",
                state=state,
                granted_scopes=list(scopes),
                token_encrypted=seal(
                    CONFIG.cipher,
                    TokenPair(access_token=tokens.access_token, refresh_token=tokens.refresh_token),
                    context=account_token_context(tenant_id, account_id),
                ),
                token_expires_at=datetime.now(UTC) + expires_in,
                capability_version=tiktok_record.RECORD.version,
                connected_by="admin-a",
                connected_at=datetime.now(UTC),
            )
        )
        await db.flush()
        db.add(TikTokAccountProfile(account_id=account_id, tenant_id=tenant_id))
    return account_id


async def test_a_usable_account_gives_a_fresh_token_and_fresh_creator_options(
    connection: AsyncConnection, world: World, api: HttpTikTokApi, fake: FakeTikTok
) -> None:
    account_id = await _tiktok_account(
        connection, api, world.a.tenant_id, expires_in=timedelta(minutes=2)
    )
    fake.creators[OPEN_ID].max_video_post_duration_sec = 300

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        target = await load_publish_target(db, world.a.tenant_id, account_id, CONFIG, api)

    assert fake.calls("refresh") == 1  # due within 10 minutes: refreshed first
    assert fake.access[target.access_token.get_secret_value()] == OPEN_ID
    assert target.creator is not None
    assert target.creator.max_video_post_duration_sec == 300
    assert target.audited is False
    await bind_test_tenant(connection, world.a.tenant_id)
    checked = await connection.scalar(select(TikTokAccountProfile.checked_at))
    assert checked is not None


async def test_another_tenants_account_is_not_found(
    connection: AsyncConnection, world: World, api: HttpTikTokApi
) -> None:
    account_id = await _tiktok_account(connection, api, world.a.tenant_id)

    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        with pytest.raises(NotFoundError):
            await load_publish_target(db, world.b.tenant_id, account_id, CONFIG, api)


async def test_a_meta_account_is_not_a_tiktok_target(
    connection: AsyncConnection, world: World, api: HttpTikTokApi
) -> None:
    page_id = await add_account(connection, world.a.tenant_id, name="Synthetic Page")

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(WrongChannelError):
            await load_publish_target(db, world.a.tenant_id, page_id, CONFIG, api)


@pytest.mark.parametrize(
    ("state", "scopes", "reason"),
    [
        (AccountState.DISCONNECTED, ("video.publish",), "DISCONNECTED"),
        (AccountState.REVOKED, ("video.publish",), "REVOKED"),
        (AccountState.TEST_ONLY, ("video.upload",), "permission_missing"),
    ],
)
async def test_an_account_that_cannot_post_is_refused_before_tiktok_is_asked(
    connection: AsyncConnection,
    world: World,
    api: HttpTikTokApi,
    fake: FakeTikTok,
    state: AccountState,
    scopes: tuple[str, ...],
    reason: str,
) -> None:
    account_id = await _tiktok_account(
        connection, api, world.a.tenant_id, state=state, scopes=scopes
    )
    before = len(fake.log)

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, CONFIG, api)

    assert refused.value.details == {"reason": reason} | (
        {"missing": ["video.publish"]} if reason == "permission_missing" else {}
    )
    assert len(fake.log) == before


async def test_revoked_access_is_refused_and_recorded(
    connection: AsyncConnection, world: World, api: HttpTikTokApi, fake: FakeTikTok
) -> None:
    account_id = await _tiktok_account(
        connection, api, world.a.tenant_id, expires_in=timedelta(minutes=1)
    )
    fake.refresh.clear()  # the creator removed the app in TikTok

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError) as refused:
            await load_publish_target(db, world.a.tenant_id, account_id, CONFIG, api)

    assert refused.value.details == {"reason": "access_revoked"}
    await bind_test_tenant(connection, world.a.tenant_id)
    row = (
        await connection.execute(
            select(ChannelAccount.state, ChannelAccount.token_encrypted).where(
                ChannelAccount.id == account_id
            )
        )
    ).one()
    assert (row.state, row.token_encrypted) == ("REVOKED", None)


async def test_a_creator_who_withdrew_the_publish_scope_is_refused(
    connection: AsyncConnection, world: World, api: HttpTikTokApi, fake: FakeTikTok
) -> None:
    account_id = await _tiktok_account(connection, api, world.a.tenant_id)
    fake.creators[OPEN_ID].scopes = ("user.info.basic", "video.upload")

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AccountNotPublishableError):
            await load_publish_target(db, world.a.tenant_id, account_id, CONFIG, api)

    await bind_test_tenant(connection, world.a.tenant_id)
    assert await connection.scalar(select(ChannelAccount.state)) == "PERMISSION_MISSING"


async def test_a_send_that_tiktok_refused_for_access_marks_the_account(
    connection: AsyncConnection, world: World, api: HttpTikTokApi
) -> None:
    account_id = await _tiktok_account(connection, api, world.a.tenant_id)

    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        await mark_access_lost(db, world.a.tenant_id, account_id)

    await bind_test_tenant(connection, world.a.tenant_id)
    assert await connection.scalar(select(ChannelAccount.state)) == "REVOKED"
