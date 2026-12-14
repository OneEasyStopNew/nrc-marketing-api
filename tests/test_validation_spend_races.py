# Validation spend reservations racing on committed data, one connection per job (NRC-26).
# Several live jobs of one tenant near its daily budget call at once: only what fits is spent.

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.core.config import get_settings
from app.db.session import create_engine, create_sessionmaker
from app.main import create_app
from app.models.enums import ValidationSpendPurpose
from app.services.providers.text_judge import MISTRAL_LARGE_3_MODEL_ID, JudgeReply, JudgeRequest
from app.services.providers.validation_cost import (
    CostCappedJudge,
    Reservation,
    ValidationBudgetReachedError,
    estimate_usd_micros,
)
from app.services.validation_spend import JobSpendLedger
from tests.conftest import (
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    StaticKeys,
    _creative,
)

JOBS = 6
# Three of the six jobs' worst cases fit; a fourth would pass the budget.
FITS = 3
REQUEST = JudgeRequest(
    system="Check the text.",
    user='{"text": "hello"}',
    rule_ids=("R-1",),
    text="hello",
    max_output_tokens=2000,
)


class CountingModel:
    # A live (not simulated) model that reports no usage, so each call settles at its worst case
    # and the count of calls that fit is exact.
    model_id = MISTRAL_LARGE_3_MODEL_ID
    is_simulated = False

    def __init__(self) -> None:
        self.calls = 0

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.calls += 1
        await asyncio.sleep(0.05)
        return JudgeReply(
            raw='{"results": []}',
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=False,
        )


class BarrierLedger(JobSpendLedger):
    # Every job prices its call before any reserves, so the reservations really race.

    def __init__(self, barrier: asyncio.Barrier, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._barrier = barrier

    async def reserve(
        self, purpose: ValidationSpendPurpose, model_id: str, estimate_usd_micros: int
    ) -> Reservation:
        async with asyncio.timeout(10):
            await self._barrier.wait()
        return await super().reserve(purpose, model_id, estimate_usd_micros)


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


@pytest.fixture
async def owner_engine(test_env: IntegrationEnv) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        yield engine
    finally:
        await engine.dispose()


async def _jobs(engine: AsyncEngine, tenant: SeededTenant, count: int) -> list[UUID]:
    # Finished brief jobs on the tenant's creative, committed as the owner (validation_spend
    # rows need a job of the tenant).
    ids = [uuid4() for _ in range(count)]
    async with engine.begin() as conn:
        for job_id in ids:
            await conn.execute(
                text(
                    "INSERT INTO jobs (id, tenant_id, kind, creative_id, creative_version,"
                    " study_snapshot_id, study_snapshot_version, state, attempt_count,"
                    " max_attempts, deadline_at, created_by)"
                    " SELECT :j, v.tenant_id, 'brief_validation', v.creative_id, v.version,"
                    " v.study_snapshot_id, s.version, 'SUCCEEDED', 0, 1, now(), 'creator-a'"
                    " FROM creative_versions v JOIN study_snapshots s"
                    " ON s.tenant_id = v.tenant_id AND s.id = v.study_snapshot_id"
                    " WHERE v.tenant_id = :t LIMIT 1"
                ),
                {"j": job_id, "t": tenant.tenant_id},
            )
    return ids


async def test_concurrent_jobs_near_the_budget_spend_only_what_fits(
    committed_worker_sessions: Sessions,
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    owner_engine: AsyncEngine,
) -> None:
    await _creative(http, AuthHeaders(signing_key), committed_tenant, committed_worker_sessions)
    job_ids = await _jobs(owner_engine, committed_tenant, JOBS)
    estimate = estimate_usd_micros(MISTRAL_LARGE_3_MODEL_ID, REQUEST)
    assert estimate is not None
    budget = estimate * FITS + estimate // 2
    cap = estimate * 2
    model = CountingModel()
    barrier = asyncio.Barrier(JOBS)
    settings = get_settings()
    # One engine per job: each reserves on its own connection, as separate workers would.
    engines = [create_engine(settings, test_env.test_worker_database_url) for _ in job_ids]

    async def job(engine_index: int, job_id: UUID) -> bool:
        ledger = BarrierLedger(
            barrier,
            create_sessionmaker(engines[engine_index]),
            committed_tenant.tenant_id,
            job_id,
            cap_usd_micros=cap,
            budget_usd_micros=budget,
        )
        try:
            await CostCappedJudge(model, cap, ledger).judge(REQUEST)
        except ValidationBudgetReachedError:
            return False
        return True

    try:
        made = await asyncio.gather(*(job(n, job_id) for n, job_id in enumerate(job_ids)))
    finally:
        for engine in engines:
            await engine.dispose()

    assert (sum(made), model.calls) == (FITS, FITS)
    async with owner_engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT state, count(*) AS n, sum(cost_usd_micros) AS total"
                    " FROM validation_spend WHERE tenant_id = :t GROUP BY state"
                ),
                {"t": committed_tenant.tenant_id},
            )
        ).all()
    assert [(r.state, r.n, int(r.total)) for r in rows] == [("settled", FITS, estimate * FITS)]
    assert estimate * FITS <= budget
