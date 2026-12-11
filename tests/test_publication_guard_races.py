# NRC-49: publishing against the clock with NRC-12's real guard, on committed data with
# independent connections (the API's, the worker's, and one that holds the creative's row lock).
# Meta is faked (FakeMeta); nothing calls the Graph API.

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.core.config import get_settings
from app.db.session import TenantSession, bind_tenant, create_engine, create_sessionmaker
from app.main import create_app
from app.models import (
    AccessGroup,
    AccessGroupGrant,
    AccessGroupMember,
    Approval,
    ChannelAccount,
    Membership,
    MembershipStudy,
    Publication,
    PublicationAttempt,
    PublicationBatch,
    SocialSet,
    SocialSetAccount,
)
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.social_access import SetPermission
from app.services.approval_placement import DispatchPlacement
from app.services.approvals import assert_dispatch_allowed
from app.services.channel_accounts import CAPABILITY_VERSION, seal_account_token
from app.services.publication_approval import ApprovalClearance
from app.services.publications import PUBLICATION_EVENT
from app.workers.connector import run_once
from app.workers.publications import PublicationDispatchHandler, Publishing
from tests.approval_flow import (
    add_image,
    create_creative,
    decide,
    get_manifest,
    image_pin,
    image_run,
    validate,
)
from tests.batch_world import BATCHES
from tests.conftest import AuthHeaders, IntegrationEnv, SeededTenant, StaticKeys
from tests.publication_world import CIPHER, PAGE_TOKEN, PUBLICATIONS, FakeMedia, FakeMeta

# Far longer than any step needs; only a session stuck behind a lock reaches it.
LOCK_WAIT_SECONDS = 15
LOCK_WAIT_POLL_SECONDS = 0.02
IMAGE_BUCKET = "synthetic-test"


@dataclass
class ClockedGuard:
    """NRC-12's real guard with the clock it reads after taking its locks injected: the worker's
    Publishing.guard seam (production passes assert_dispatch_allowed with the real clock)."""

    reading: datetime

    async def __call__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        approval_id: UUID,
        *,
        placement: DispatchPlacement,
        now: datetime | None = None,
    ) -> ApprovalClearance:
        return await assert_dispatch_allowed(
            db, tenant_id, approval_id, placement=placement, now=now, clock=lambda: self.reading
        )


@pytest.fixture
async def owner_engine(test_env: IntegrationEnv) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    yield engine
    await engine.dispose()


@pytest.fixture
async def worker_sessions(
    test_env: IntegrationEnv,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # The worker's own login role and session setup, on its own connections.
    engine = create_engine(get_settings(), test_env.test_worker_database_url)
    yield create_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
async def page(committed_tenant: SeededTenant, owner_engine: AsyncEngine) -> UUID:
    """A connected Page with a sealed token, in a social set whose group (reviewer-a and
    publisher-a) may publish to it. Committed; the committed tenant's teardown removes it."""
    tenant = committed_tenant.tenant_id
    account_id = uuid4()
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant)
        for sub, roles in (("reviewer-a", ["reviewer"]), ("publisher-a", ["publisher"])):
            db.add(Membership(tenant_id=tenant, user_sub=sub, roles=roles))
        await db.flush()
        db.add_all(
            MembershipStudy(tenant_id=tenant, user_sub=sub, study_id=study)
            for sub in ("reviewer-a", "publisher-a")
            for study in (committed_tenant.study_id, committed_tenant.closed_study_id)
        )
        account = ChannelAccount(
            id=account_id,
            tenant_id=tenant,
            channel=AccountChannel.FACEBOOK,
            provider_account_id="104567890123456",
            page_id="104567890123456",
            name="Synthetic Clinic North",
            state=AccountState.CONNECTED,
            capability_version=CAPABILITY_VERSION,
            connected_by="admin-a",
            connected_at=datetime(2026, 11, 30, tzinfo=UTC),
        )
        account.token_encrypted = seal_account_token(CIPHER, account, PAGE_TOKEN)
        social_set = SocialSet(
            tenant_id=tenant, name="Brand North", name_key="brand north", created_by="admin-a"
        )
        group = AccessGroup(
            tenant_id=tenant, name="Brand North team", name_key="brand north team", created_by="a"
        )
        db.add_all([account, social_set, group])
        await db.flush()
        db.add(
            SocialSetAccount(
                tenant_id=tenant,
                account_id=account_id,
                social_set_id=social_set.id,
                added_by="admin-a",
            )
        )
        db.add_all(
            AccessGroupMember(tenant_id=tenant, group_id=group.id, user_sub=sub, added_by="a")
            for sub in ("reviewer-a", "publisher-a")
        )
        db.add(
            AccessGroupGrant(
                tenant_id=tenant,
                group_id=group.id,
                social_set_id=social_set.id,
                permission=SetPermission.PUBLISH,
                granted_by="admin-a",
            )
        )
        await db.commit()
    return account_id


@pytest.fixture
async def http(page: UUID, signing_key: RSAPrivateKey) -> AsyncIterator[httpx.AsyncClient]:
    # The API with its lifespan, so its approval guard is the production one.
    app: FastAPI = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _until_waiting(test_env: IntegrationEnv, sessions: int) -> None:
    # Returns once this many lock requests on the test database are queued.
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with asyncio.timeout(LOCK_WAIT_SECONDS), engine.connect() as conn:
            while True:
                waiting = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
                        " WHERE NOT l.granted AND a.datname = current_database()"
                    )
                )
                await conn.rollback()
                if (waiting or 0) >= sessions:
                    return
                await asyncio.sleep(LOCK_WAIT_POLL_SECONDS)
    finally:
        await engine.dispose()


@dataclass(frozen=True)
class ApprovedImage:
    creative_id: str
    asset_id: UUID
    approval_id: UUID
    manifest_sha256: str


async def _approved_image(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    owner_engine: AsyncEngine,
    worker: async_sessionmaker[AsyncSession],
    page: UUID,
) -> ApprovedImage:
    # A creative with brief, caption and image validated, approved for page. Committed.
    creative = await create_creative(http, auth, tenant)
    for kind in ("brief", "text"):
        await validate(http, auth, tenant.tenant_id, creative["id"], 1, kind, worker)
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        asset_id, checksum = await add_image(db, tenant, creative["id"], 1)
        db.add(image_run(tenant, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
        await db.commit()
    view = await get_manifest(http, auth, tenant.tenant_id, creative["id"], account=page)
    decided = await decide(http, auth, tenant.tenant_id, view)
    assert decided.status_code == 201, decided.text
    return ApprovedImage(
        creative["id"], asset_id, UUID(decided.json()["approval_id"]), view["manifest_sha256"]
    )


async def _hold_creative(blocker: AsyncConnection, tenant_id: UUID, creative_id: object) -> None:
    # An edit (or any writer) holds the creative's row lock until blocker commits.
    await blocker.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )
    await blocker.execute(
        text("SELECT 1 FROM creatives WHERE id = :c FOR UPDATE"), {"c": creative_id}
    )


async def _scheduled_image_post(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    owner_engine: AsyncEngine,
    worker: async_sessionmaker[AsyncSession],
    page: UUID,
) -> tuple[UUID, UUID, datetime]:
    """Validated, approved for page and scheduled to publish now. The approval is made to expire
    in five minutes. Returns the publication, the creative and the approval's expiry."""
    approved = await _approved_image(http, auth, tenant, owner_engine, worker, page)
    creative = {"id": approved.creative_id}
    asset_id, approval_id = approved.asset_id, approved.approval_id
    view = {"manifest_sha256": approved.manifest_sha256}
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        await db.execute(
            update(Approval).where(Approval.id == approval_id).values(expires_at=expires_at)
        )
        await db.commit()
    created = await http.post(
        PUBLICATIONS,
        headers=auth("publisher-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "approval_id": str(approval_id),
            "approval_manifest_hash": view["manifest_sha256"],
            "channel_account_id": str(page),
            "content_type": "image",
            "asset_id": str(asset_id),
            "publish_now": True,
        },
    )
    assert created.status_code == 202, created.text
    return UUID(created.json()["publication_id"]), UUID(creative["id"]), expires_at


async def test_an_approval_expiring_while_dispatch_waits_for_the_creative_lock_blocks_the_post(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    page: UUID,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    tenant = committed_tenant
    publication_id, creative_id, expires_at = await _scheduled_image_post(
        http, AuthHeaders(signing_key), tenant, owner_engine, worker_sessions, page
    )
    meta = FakeMeta()
    # The dispatcher's clock: before expiry when the dispatch starts.
    guard = ClockedGuard(reading=datetime.now(UTC))
    handler = PublicationDispatchHandler(
        Publishing(
            publisher=meta,
            instagram=None,
            guard=guard,
            cipher=CIPHER,
            media=FakeMedia(bucket=IMAGE_BUCKET),
        )
    )

    async with owner_engine.connect() as blocker:
        await _hold_creative(blocker, tenant.tenant_id, creative_id)
        async with asyncio.TaskGroup() as group:
            dispatch = group.create_task(
                run_once(
                    worker_sessions,
                    {},
                    None,
                    get_settings(),
                    event_handlers={PUBLICATION_EVENT: handler},
                    max_events=1,
                )
            )
            await _until_waiting(test_env, 1)
            # The approval expires while the dispatch is queued behind the lock.
            guard.reading = expires_at + timedelta(seconds=1)
            await blocker.commit()

    assert dispatch.result() == 1
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        publication = await db.get(Publication, publication_id)
        attempts = list(
            await db.scalars(
                select(PublicationAttempt).where(
                    PublicationAttempt.publication_id == publication_id
                )
            )
        )
    assert publication is not None
    assert (publication.state.value, publication.state_code) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert publication.state_message is not None
    assert '"stale_reasons": ["EXPIRED"]' in publication.state_message
    # Nothing reached the provider: no attempt was submitted and Meta was never called.
    assert [(a.state.value, a.submitted_at, a.provider_post_id) for a in attempts] == [
        ("BLOCKED", None, None)
    ]
    assert meta.calls == []


async def test_two_batch_requests_with_one_key_at_once_make_one_batch(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    page: UUID,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    # NRC-68: a retry sent while the first request still waits on the approval locks finds no
    # replay, then sees the first one's publications. It must get that batch back, not a 409.
    tenant = committed_tenant
    auth = AuthHeaders(signing_key)
    approved = await _approved_image(http, auth, tenant, owner_engine, worker_sessions, page)
    headers = auth("publisher-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex})
    body = {
        "creative_id": approved.creative_id,
        "creative_version": 1,
        "approval_id": str(approved.approval_id),
        "approval_manifest_hash": approved.manifest_sha256,
        "channel_account_ids": [str(page)],
        "content_type": "image",
        "asset_id": str(approved.asset_id),
        "publish_now": True,
    }

    async with owner_engine.connect() as blocker:
        await _hold_creative(blocker, tenant.tenant_id, approved.creative_id)
        async with asyncio.TaskGroup() as group:
            sent = [
                group.create_task(http.post(BATCHES, headers=headers, json=body)) for _ in range(2)
            ]
            # Both passed the replay check and wait on the creative behind the edit.
            await _until_waiting(test_env, 2)
            await blocker.commit()

    responses = [task.result() for task in sent]
    assert [response.status_code for response in responses] == [202, 202], [
        response.text for response in responses
    ]
    assert len({response.json()["batch_id"] for response in responses}) == 1
    assert sorted(response.headers.get("Idempotent-Replayed", "") for response in responses) == [
        "",
        "true",
    ]
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        batches = list(
            await db.scalars(
                select(PublicationBatch.id).where(
                    PublicationBatch.creative_id == UUID(approved.creative_id)
                )
            )
        )
        publications = list(
            await db.scalars(
                select(Publication.id).where(Publication.creative_id == UUID(approved.creative_id))
            )
        )
    assert [str(batch_id) for batch_id in batches] == [responses[0].json()["batch_id"]]
    assert len(publications) == 1
