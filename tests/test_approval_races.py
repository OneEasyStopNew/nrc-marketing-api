# Approval races on committed data with independent connections (NRC-12): approve against edit,
# dispatch against study closure, and dispatch against the clock. Each race is forced into one
# order by holding a lock and waiting until the contenders queue behind it, so both orders are
# tested every run.

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.core.config import get_settings
from app.core.errors import ApprovalNotFreshError
from app.db.session import TenantSession, bind_tenant, create_engine, create_sessionmaker
from app.main import create_app
from app.models import (
    Approval,
    ApprovalInvalidation,
    Membership,
    MembershipStudy,
    StudySnapshot,
)
from app.models.enums import Language, RecruitmentStatus
from app.services.approvals import DispatchClearance, assert_dispatch_allowed, utc_now
from app.services.study_locks import lock_study_for_change
from scripts.reconcile_approvals import reconcile
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.approval_flow import (
    PLACEMENT,
    add_image,
    create_creative,
    decide,
    edit,
    get_manifest,
    history,
    image_pin,
    image_run,
    review_accounts,
    validate,
)
from tests.conftest import AuthHeaders, IntegrationEnv, SeededTenant, Sessions, StaticKeys

# Far longer than any of these steps needs; only a session stuck behind a lock reaches it.
LOCK_WAIT_SECONDS = 15
LOCK_WAIT_POLL_SECONDS = 0.02

Outcome = DispatchClearance | ApprovalNotFreshError


# Image runs are inserted as NRC-8 (#36) stores them; this build reads their pins only
# through the simulation (tests/simulated_image_pins.py).
pytestmark = pytest.mark.usefixtures("simulated_image_pins")


@pytest.fixture
async def owner_engine(test_env: IntegrationEnv) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    yield engine
    await engine.dispose()


@pytest.fixture
async def app_sessions(test_env: IntegrationEnv) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # The API's own role and session setup, on connections independent of the requests'.
    engine = create_engine(get_settings(), test_env.test_database_url)
    yield create_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
async def tenant(committed_tenant: SeededTenant, owner_engine: AsyncEngine) -> SeededTenant:
    # The committed tenant has a creator only; add a reviewer with access to both studies.
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, committed_tenant.tenant_id)
        db.add(
            Membership(
                tenant_id=committed_tenant.tenant_id, user_sub="reviewer-a", roles=["reviewer"]
            )
        )
        await db.flush()
        db.add_all(
            MembershipStudy(
                tenant_id=committed_tenant.tenant_id, user_sub="reviewer-a", study_id=study
            )
            for study in (committed_tenant.study_id, committed_tenant.closed_study_id)
        )
        db.add_all(review_accounts(committed_tenant.tenant_id))
        await db.commit()
    return committed_tenant


@pytest.fixture
async def http(
    tenant: SeededTenant, signing_key: RSAPrivateKey
) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _ready(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    owner_engine: AsyncEngine,
    worker: Sessions,
) -> dict[str, Any]:
    # Brief and caption validated through the API and the validation worker; the image and its
    # run as NRC-8 will store them.
    creative = await create_creative(http, auth, tenant)
    for kind in ("brief", "text"):
        await validate(http, auth, tenant.tenant_id, creative["id"], 1, kind, worker)
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        asset_id, checksum = await add_image(db, tenant, creative["id"], 1)
        db.add(image_run(tenant, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
        await db.commit()
    return creative


async def _until_waiting(test_env: IntegrationEnv, sessions: int) -> None:
    # Returns once this many lock requests on the test database are queued, instead of sleeping
    # and hoping they got there. Another session's lock wait has no event to await, so this polls.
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


@pytest.mark.parametrize("first", ["approval", "edit"])
async def test_an_approval_racing_an_edit_never_approves_old_content(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    committed_worker_sessions: Sessions,
    first: str,
) -> None:
    auth = AuthHeaders(signing_key)
    creative = await _ready(http, auth, tenant, owner_engine, committed_worker_sessions)
    view = await get_manifest(http, auth, tenant.tenant_id, creative["id"])
    calls: dict[str, Callable[[], Coroutine[Any, Any, httpx.Response]]] = {
        "approval": lambda: decide(http, auth, tenant.tenant_id, view),
        "edit": lambda: edit(http, auth, tenant.tenant_id, creative["id"], 1),
    }
    second = "edit" if first == "approval" else "approval"

    # Hold the creative row so both requests queue on it in a known order, then let them go.
    async with owner_engine.connect() as blocker:
        await blocker.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant.tenant_id)}
        )
        await blocker.execute(
            text("SELECT 1 FROM creatives WHERE id = :c FOR UPDATE"), {"c": creative["id"]}
        )
        async with asyncio.TaskGroup() as group:
            ahead = group.create_task(calls[first]())
            await _until_waiting(test_env, 1)
            behind = group.create_task(calls[second]())
            await _until_waiting(test_env, 2)
            await blocker.commit()
    responses = {first: ahead.result(), second: behind.result()}
    record = await history(http, auth, tenant.tenant_id, creative["id"])

    assert responses["edit"].status_code == 200, responses["edit"].text
    assert record["effective"]["state"] != "APPROVED"
    if first == "approval":
        assert responses["approval"].status_code == 201, responses["approval"].text
        [item] = record["items"]
        assert item["fresh"] is False
        assert [(i["reason"], i["source"]) for i in item["invalidations"]] == [
            ("CONTENT_CHANGED", "edit")
        ]
    else:
        assert responses["approval"].status_code == 409
        blockers = responses["approval"].json()["details"]["blockers"]
        assert [b["code"] for b in blockers] == ["NOT_CURRENT_VERSION"]
        assert record["items"] == []


async def _approved(
    http: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    owner_engine: AsyncEngine,
    worker: Sessions,
) -> UUID:
    creative = await _ready(http, auth, tenant, owner_engine, worker)
    view = await get_manifest(http, auth, tenant.tenant_id, creative["id"])
    response = await decide(http, auth, tenant.tenant_id, view)
    assert response.status_code == 201, response.text
    return UUID(response.json()["approval_id"])


def _closed_snapshot(tenant: SeededTenant) -> StudySnapshot:
    return StudySnapshot(
        id=uuid4(),
        tenant_id=tenant.tenant_id,
        study_id=tenant.study_id,
        version=2,
        title="[SYNTHETIC] Open study",
        recruitment_status=RecruitmentStatus.CLOSED,
        language=Language.EN,
        facts=SYNTHETIC_FACTS,
        source_ref="synthetic:test-fixture",
        approved_by="synthetic-fixture",
        approved_at=datetime(2026, 11, 30, tzinfo=UTC),
        is_synthetic=True,
    )


async def _close_study(owner_engine: AsyncEngine, tenant: SeededTenant) -> None:
    # What a study import must do: take the study's lock, then insert the closing snapshot.
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        await lock_study_for_change(db, tenant.study_id)
        db.add(_closed_snapshot(tenant))
        await db.commit()


async def _dispatch(
    sessions: async_sessionmaker[AsyncSession],
    tenant: SeededTenant,
    approval_id: UUID,
    *,
    now: datetime | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> Outcome:
    async with sessions() as db:
        await bind_tenant(db, tenant.tenant_id)
        try:
            clearance = await assert_dispatch_allowed(
                db, tenant.tenant_id, approval_id, placement=PLACEMENT, now=now, clock=clock
            )
        except ApprovalNotFreshError as refused:
            return refused
        await db.commit()
    return clearance


def _stale_reasons(outcome: Outcome) -> list[object]:
    assert isinstance(outcome, ApprovalNotFreshError)
    reasons = (outcome.details or {})["stale_reasons"]
    assert isinstance(reasons, list)
    return reasons


async def test_a_dispatch_waiting_on_a_study_closure_sees_the_closed_study(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    app_sessions: async_sessionmaker[AsyncSession],
    committed_worker_sessions: Sessions,
) -> None:
    approval_id = await _approved(
        http, AuthHeaders(signing_key), tenant, owner_engine, committed_worker_sessions
    )

    # The closure has inserted its snapshot but not committed. Without the study lock the
    # dispatch would read the open snapshot and clear the approval.
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as closer:
        await bind_tenant(closer, tenant.tenant_id)
        await lock_study_for_change(closer, tenant.study_id)
        closer.add(_closed_snapshot(tenant))
        await closer.flush()
        async with asyncio.TaskGroup() as group:
            dispatch = group.create_task(_dispatch(app_sessions, tenant, approval_id))
            await _until_waiting(test_env, 1)
            await closer.commit()

    assert "STUDY_CLOSED" in _stale_reasons(dispatch.result())
    async with AsyncSession(owner_engine) as db:
        recorded = await db.scalar(
            select(func.count())
            .select_from(ApprovalInvalidation)
            .where(
                ApprovalInvalidation.approval_id == approval_id,
                ApprovalInvalidation.source == "dispatch",
            )
        )
    assert recorded == 2


async def test_a_study_closure_waits_for_a_dispatch_in_progress(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    app_sessions: async_sessionmaker[AsyncSession],
    committed_worker_sessions: Sessions,
) -> None:
    approval_id = await _approved(
        http, AuthHeaders(signing_key), tenant, owner_engine, committed_worker_sessions
    )

    async with app_sessions() as db:
        await bind_tenant(db, tenant.tenant_id)
        clearance = await assert_dispatch_allowed(
            db, tenant.tenant_id, approval_id, placement=PLACEMENT
        )
        async with asyncio.TaskGroup() as group:
            closure = group.create_task(_close_study(owner_engine, tenant))
            await _until_waiting(test_env, 1)
            # Still queued behind the dispatch: NRC-14 records its dispatch here and commits.
            assert not closure.done()
            await db.commit()
    after = await _dispatch(app_sessions, tenant, approval_id)

    assert clearance.approval_id == approval_id
    assert "STUDY_CLOSED" in _stale_reasons(after)


async def test_an_approval_expiring_while_the_dispatch_waits_for_the_lock_is_refused(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
    app_sessions: async_sessionmaker[AsyncSession],
    committed_worker_sessions: Sessions,
) -> None:
    approval_id = await _approved(
        http, AuthHeaders(signing_key), tenant, owner_engine, committed_worker_sessions
    )
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant.tenant_id)
        creative_id, expires_at = (
            await db.execute(
                select(Approval.creative_id, Approval.expires_at).where(Approval.id == approval_id)
            )
        ).one()
    assert expires_at is not None
    # The dispatcher's clock: one second before expiry when it starts, as NRC-14 samples it.
    clock_reading = [expires_at - timedelta(seconds=1)]

    async with owner_engine.connect() as blocker:
        await blocker.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant.tenant_id)}
        )
        await blocker.execute(
            text("SELECT 1 FROM creatives WHERE id = :c FOR UPDATE"), {"c": creative_id}
        )
        async with asyncio.TaskGroup() as group:
            dispatch = group.create_task(
                _dispatch(
                    app_sessions,
                    tenant,
                    approval_id,
                    now=clock_reading[0],
                    clock=lambda: clock_reading[0],
                )
            )
            await _until_waiting(test_env, 1)
            # The approval expires while the dispatch is queued behind the edit's lock.
            clock_reading[0] = expires_at + timedelta(seconds=1)
            await blocker.commit()

    assert _stale_reasons(dispatch.result()) == ["EXPIRED"]


async def test_the_reconcile_script_records_invalidations_once(
    http: httpx.AsyncClient,
    tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    owner_engine: AsyncEngine,
    committed_worker_sessions: Sessions,
) -> None:
    await _approved(http, AuthHeaders(signing_key), tenant, owner_engine, committed_worker_sessions)
    await _close_study(owner_engine, tenant)

    first = await reconcile(owner_engine, [tenant.tenant_id])
    again = await reconcile(owner_engine, [tenant.tenant_id])

    assert first == [f"tenant={tenant.tenant_id} invalidations=2"]
    assert again == [f"tenant={tenant.tenant_id} invalidations=0"]
