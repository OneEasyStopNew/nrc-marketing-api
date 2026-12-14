# NRC-32 review: a draft's image list and the library archive (NRC-3) on committed data, each in
# its own transaction. One holds the asset's archive lock mid-change while the other runs for
# real; whichever commits first wins and the other is refused, so a current list never points
# at an archived image.

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.db.session import TenantSession, bind_tenant
from app.main import create_app
from app.models import AssetArchiveEvent, CreativeMediaItem
from app.models.enums import ArchiveAction
from tests.approval_flow import API, add_image, create_creative
from tests.conftest import AuthHeaders, IntegrationEnv, SeededTenant, StaticKeys

ITEMS = f"{API}/creatives/{{}}/media-items"
# Far longer than any step needs; only a request stuck behind a lock reaches it.
LOCK_WAIT_SECONDS = 15
LOCK_WAIT_POLL_SECONDS = 0.02


@pytest.fixture
async def owner_engine(test_env: IntegrationEnv) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    yield engine
    await engine.dispose()


@pytest.fixture
async def http(
    committed_tenant: SeededTenant, signing_key: RSAPrivateKey
) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _draft(
    http: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, engine: AsyncEngine
) -> tuple[str, list[UUID]]:
    # A Facebook draft (multi-photo posts) with two generated images of its version 1. Committed.
    creative = await create_creative(http, auth, tenant, channel="facebook")
    async with AsyncSession(engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        assets = [
            (await add_image(db, tenant, creative["id"], 1, mime_type="image/png"))[0]
            for _ in range(2)
        ]
        await db.commit()
    return creative["id"], assets


async def _hold_archive_lock(conn: AsyncConnection, tenant_id: UUID, asset_id: UUID) -> None:
    # The lock archive, restore and a new listing take for this asset, held until conn commits.
    await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)})
    key = func.hashtextextended(f"asset-archive:{asset_id}", 0)
    await conn.execute(select(func.pg_advisory_xact_lock(key)))


async def _waits_for_lock(test_env: IntegrationEnv, request: asyncio.Task[httpx.Response]) -> bool:
    # True once the request is queued behind a lock; False if it finished without waiting.
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with asyncio.timeout(LOCK_WAIT_SECONDS), engine.connect() as conn:
            while not request.done():
                waiting = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
                        " WHERE NOT l.granted AND a.datname = current_database()"
                    )
                )
                await conn.rollback()
                if waiting:
                    return True
                await asyncio.sleep(LOCK_WAIT_POLL_SECONDS)
            return False
    finally:
        await engine.dispose()


async def _current_list(engine: AsyncEngine, tenant_id: UUID, creative_id: str) -> list[UUID]:
    async with AsyncSession(engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant_id)
        rows = (
            await db.execute(
                select(CreativeMediaItem.revision, CreativeMediaItem.asset_id)
                .where(CreativeMediaItem.creative_id == UUID(creative_id))
                .order_by(CreativeMediaItem.revision.desc(), CreativeMediaItem.position)
            )
        ).all()
    latest = rows[0].revision if rows else None
    return [row.asset_id for row in rows if row.revision == latest]


async def test_an_image_archived_while_it_is_being_listed_is_refused_for_the_list(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
) -> None:
    tenant = committed_tenant
    auth = AuthHeaders(signing_key)
    creative_id, assets = await _draft(http, auth, tenant, owner_engine)

    async with owner_engine.connect() as archive:
        # An archive of the second image has checked its uses (none) and written its event, but
        # not committed yet.
        await _hold_archive_lock(archive, tenant.tenant_id, assets[1])
        await archive.execute(
            insert(AssetArchiveEvent).values(
                tenant_id=tenant.tenant_id,
                asset_id=assets[1],
                action=ArchiveAction.ARCHIVED.value,
                actor="creator-a",
                reason="Wrong study photo",
            )
        )
        listing = asyncio.create_task(
            http.put(
                ITEMS.format(creative_id),
                headers=auth("creator-a", tenant.tenant_id, **{"If-Match": '"1"'}),
                json={"asset_ids": [str(asset) for asset in assets]},
            )
        )
        waited = await _waits_for_lock(test_env, listing)
        await archive.commit()
    response = await listing

    # The list waited for the archive, then saw it.
    assert waited, response.text
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "ASSET_ARCHIVED"
    assert await _current_list(owner_engine, tenant.tenant_id, creative_id) == []


async def test_an_image_being_listed_cannot_be_archived_until_the_list_drops_it(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
) -> None:
    tenant = committed_tenant
    auth = AuthHeaders(signing_key)
    creative_id, assets = await _draft(http, auth, tenant, owner_engine)

    async with owner_engine.connect() as listing:
        # A list update holds the image's lock and has written the new list, not committed yet.
        await _hold_archive_lock(listing, tenant.tenant_id, assets[1])
        await listing.execute(
            insert(CreativeMediaItem),
            [
                {
                    "tenant_id": tenant.tenant_id,
                    "creative_id": UUID(creative_id),
                    "creative_version": 1,
                    "revision": 1,
                    "position": position,
                    "asset_id": asset,
                    "created_by": "creator-a",
                }
                for position, asset in enumerate(assets)
            ],
        )
        archiving = asyncio.create_task(
            http.post(
                f"{API}/assets/{assets[1]}/archive",
                headers=auth("creator-a", tenant.tenant_id),
                json={},
            )
        )
        waited = await _waits_for_lock(test_env, archiving)
        await listing.commit()
    response = await archiving

    # The archive waited for the list, then found the draft using the image.
    assert waited, response.text
    assert response.status_code == 409, response.text
    assert (response.json()["code"], response.json()["details"]) == (
        "ASSET_IN_USE",
        {"creatives": [creative_id]},
    )
    assert await _current_list(owner_engine, tenant.tenant_id, creative_id) == assets
