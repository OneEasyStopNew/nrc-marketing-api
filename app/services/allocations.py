"""Tenant allocations (NRC-43): a tenant's monthly cap on provider spend (images and clips).

Separate from the provider balance: organisations that share one provider account (staging) can
each be held to a part of it, and production can keep NRC's own spend under a budget. Set by the
tenant's administrator; no allocation (or amount NULL) means no cap, which is how every tenant
starts. A month is the UTC calendar month of a job's creation; it counts what was billed
(confirmed cost, else the estimate) and what is still held.

Checked twice, both under the tenant's generation admission lock (pg advisory lock
generation:<tenant>, the one app.services.jobs.create takes):
- at admission, against the model's highest price (check_admission: 429 ALLOCATION_EXHAUSTED);
- when the worker prices and reserves the job, against its exact estimate (admits), in the
  transaction that reserves it, so two jobs can never both take the last of the allocation.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import GenerationLimitError
from app.models import Job, TenantAllocation
from app.models.enums import AllocationPeriod, ExecutionState, GenerationLimitReason
from app.models.jobs import SpendState
from app.schemas.usage import BalanceAllocation, TenantAllocationRead, TenantAllocationSet
from app.services.analytics.common import usd_from_micros
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from app.services.spend import usd_micros

# A generation in these states with no spend state has been admitted but not reserved yet.
NOT_YET_RESERVED: Final = (ExecutionState.QUEUED, ExecutionState.RUNNING)


@dataclass(frozen=True, slots=True)
class AllocationUse:
    allocation: TenantAllocation | None
    period_start: datetime
    # Billed this month: the confirmed cost, else the estimate.
    billed: int
    # Held for running generations created this month.
    reserved: int

    @property
    def amount(self) -> int | None:
        return None if self.allocation is None else self.allocation.amount_usd_micros

    @property
    def remaining(self) -> int | None:
        amount = self.amount
        return None if amount is None else max(0, amount - self.billed - self.reserved)


def month_start(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def lock(db: AsyncSession, tenant_id: UUID) -> None:
    # The admission lock of app.services.jobs.create; held to the end of the transaction.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"generation:{tenant_id}", 0)))
    )


async def use(db: AsyncSession, tenant_id: UUID, provider: str, now: datetime) -> AllocationUse:
    allocation = (
        await db.execute(
            select(TenantAllocation)
            .where(TenantAllocation.tenant_id == tenant_id, TenantAllocation.provider == provider)
            .order_by(TenantAllocation.created_at.desc(), TenantAllocation.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    start = month_start(now)
    cost = func.coalesce(
        Job.provider_cost_actual_usd_micros, Job.provider_cost_estimate_usd_micros, 0
    )
    row = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(cost).filter(Job.provider_spend_state == SpendState.COMMITTED), 0
                ),
                func.coalesce(
                    func.sum(cost).filter(Job.provider_spend_state == SpendState.RESERVED), 0
                ),
            ).where(
                Job.tenant_id == tenant_id,
                Job.provider == provider,
                Job.created_at >= start,
            )
        )
    ).one()
    return AllocationUse(
        allocation=allocation, period_start=start, billed=int(row[0]), reserved=int(row[1])
    )


def worst_case_usd_micros(settings: Settings, model: str) -> int:
    # The most one image or clip of this model can be priced at when the worker estimates it.
    if model in PINNED_VIDEO_MODELS:
        # The worker refuses a clip priced above this (COST_ABOVE_LIMIT), so nothing costs more.
        return usd_micros(settings.video_max_cost_usd_per_clip)
    pinned = PINNED_MODELS.get(model)
    cap = usd_micros(settings.generation_max_cost_usd_per_image)
    if pinned is None:
        return cap
    if pinned.price_is_fixed:
        return usd_micros(pinned.estimated_usd_per_image)
    # Token-priced: the reserve when the provider quotes no dollar price, but a quote can be
    # anything up to the per-image cap (app.workers.connector._estimate_usd_micros).
    return max(cap, usd_micros(settings.generation_unpriced_reserve_usd_per_image))


async def _admitted(
    db: AsyncSession, tenant_id: UUID, provider: str, period_start: datetime, settings: Settings
) -> int:
    # Generations created this period that have not reserved their spend yet (queued, or running
    # up to the reservation), at their estimate if priced, else their model's highest price.
    rows = (
        await db.execute(
            select(
                Job.model,
                func.count(),
                func.coalesce(func.sum(Job.provider_cost_estimate_usd_micros), 0),
                func.count(Job.provider_cost_estimate_usd_micros),
            )
            .where(
                Job.tenant_id == tenant_id,
                Job.provider == provider,
                Job.created_at >= period_start,
                Job.provider_spend_state.is_(None),
                Job.state.in_(NOT_YET_RESERVED),
            )
            .group_by(Job.model)
        )
    ).all()
    total = 0
    for model, jobs, priced, with_estimate in rows:
        unpriced = int(jobs) - int(with_estimate)
        total += int(priced or 0) + unpriced * worst_case_usd_micros(settings, model or "")
    return total


async def check_admission(
    db: AsyncSession,
    tenant_id: UUID,
    provider: str,
    model: str,
    settings: Settings,
    now: datetime,
) -> None:
    """Refuse a new generation the allocation can't cover. Call under the admission lock.

    Generations admitted earlier and not priced yet hold nothing, so they are counted here at
    their estimate, else their model's highest price: a burst of requests gets 429s, not jobs
    the worker then fails ALLOCATION_EXHAUSTED.

    Raises:
        GenerationLimitError: details.reason ALLOCATION_EXHAUSTED.
    """
    current = await use(db, tenant_id, provider, now)
    remaining = current.remaining
    if remaining is None:
        return
    remaining -= await _admitted(db, tenant_id, provider, current.period_start, settings)
    if worst_case_usd_micros(settings, model) > remaining:
        raise GenerationLimitError(
            "This month's generation allocation is used up.",
            details={"reason": GenerationLimitReason.ALLOCATION_EXHAUSTED},
        )


async def admits(
    db: AsyncSession,
    tenant_id: UUID,
    job_id: UUID,
    provider: str,
    estimate: int,
    created_at: datetime,
) -> bool:
    """Whether the allocation covers this job's exact estimate. Takes the admission lock.

    Called in the transaction that reserves the job (app.workers.connector), before
    app.services.spend.reserve. A job that already holds its reservation (a retry before the
    provider accepted it) is admitted again without counting itself twice. The job's creation
    time picks the month, as use() counts it: a job created on the last day and reserved after
    midnight is checked against the month it is counted in.
    """
    await lock(db, tenant_id)
    state = await db.scalar(select(Job.provider_spend_state).where(Job.id == job_id))
    if state is SpendState.RESERVED:
        return True
    remaining = (await use(db, tenant_id, provider, created_at)).remaining
    return remaining is None or estimate <= remaining


def for_balance(current: AllocationUse) -> BalanceAllocation | None:
    remaining = current.remaining
    if current.amount is None or remaining is None:
        return None
    return BalanceAllocation(
        allocated=usd_from_micros(current.amount),
        confirmed_used=usd_from_micros(current.billed),
        reserved=usd_from_micros(current.reserved),
        remaining=usd_from_micros(remaining),
    )


def _read(current: AllocationUse) -> TenantAllocationRead:
    allocation = current.allocation
    remaining = current.remaining
    return TenantAllocationRead(
        amount=None if current.amount is None else usd_from_micros(current.amount),
        period=AllocationPeriod.MONTH,
        period_start=current.period_start,
        billed=usd_from_micros(current.billed),
        reserved=usd_from_micros(current.reserved),
        remaining=None if remaining is None else usd_from_micros(remaining),
        set_by=None if allocation is None else allocation.set_by,
        set_at=None if allocation is None else allocation.created_at,
    )


async def read(
    db: AsyncSession, ctx: TenantContext, provider: str, now: datetime
) -> TenantAllocationRead:
    return _read(await use(db, ctx.tenant_id, provider, now))


async def set_allocation(
    db: AsyncSession,
    ctx: TenantContext,
    data: TenantAllocationSet,
    provider: str,
    now: datetime,
) -> TenantAllocationRead:
    # Insert-only: every change stays on record with who made it.
    db.add(
        TenantAllocation(
            tenant_id=ctx.tenant_id,
            provider=provider,
            period=AllocationPeriod.MONTH,
            amount_usd_micros=None if data.amount is None else usd_micros(data.amount),
            set_by=ctx.principal.sub,
            # The latest row is in force: stamped by the clock, not the transaction start, so
            # two changes are always ordered.
            created_at=func.clock_timestamp(),
        )
    )
    await db.flush()
    result = _read(await use(db, ctx.tenant_id, provider, now))
    await db.commit()
    return result
