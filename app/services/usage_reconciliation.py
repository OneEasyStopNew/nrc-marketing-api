"""Hourly usage reconciliation (NRC-42): the provider's usage report against our billed jobs.

Higgsfield reports no cost per request; its usage report gives, per model and UTC hour and per
API key, how many generations completed and what they cost. Each run:

1. reads the hours between USAGE_RECONCILE_LOOKBACK_HOURS ago and USAGE_RECONCILE_LAG_MINUTES ago
   for this environment's key, and keeps every figure it saw (provider_usage_buckets);
2. compares, per model and hour, the provider's count with our billed jobs of every tenant
   (usage_billed_jobs(): jobs whose spend was committed, by completion time). An hour whose
   counts differ is tried together with the next one (a generation finishing near the hour can
   land on either side); otherwise it is a mismatch: logged, counted, and nothing in it confirmed;
3. confirms a cost only when it is exact: a model with a fixed price (PINNED_MODELS
   price_is_fixed) where unit_price x quantity = cost gives every job of the hour that price
   (USAGE_FLAT); an hour holding one generation gives that job the hour's cost (USAGE_SINGLE). A
   token-priced model's hour with several images stays estimated: its total is on record, but no
   per-image share is ever written as a confirmed cost. A confirmed cost is written once (guarded
   on NULL), and provider_spend.committed moves from the estimate to it in the same transaction,
   so a rerun or an overlapping window changes nothing;
4. records each tenant's balance as COMPUTED (usage_balance_records) and opens or clears its
   billing alerts (app.services.billing_alerts).

An equal count is not identity: the report counts per key, so a request from outside the app can
stand in for one of ours that is late or was never billed. Step 3 writes nothing unless the key is
used by this environment's worker alone (USAGE_RECONCILE_DEDICATED_KEY) and no hour of the window
shows usage our jobs don't explain. On a shared key (staging) every run still stores the figures
and counts matches and mismatches, but every job stays estimated.
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.session import bind_tenant
from app.models import ProviderUsageBucket, UsageBalanceRecord, UsageReconciliationRun
from app.models.enums import ActualCostSource, BalanceRecordBasis, ReconciliationStatus
from app.services import billing_alerts, spend, usage
from app.services.providers.base import ProviderError
from app.services.providers.higgsfield_usage import UsageReport, UsageRow
from app.services.providers.pinned_models import PINNED_MODELS

logger = logging.getLogger(__name__)

# usage_billed_jobs() returns at most this many jobs; a run that reaches it fails rather than
# reconciling part of its window. Generation is capped per tenant per day far below it.
MAX_BILLED_JOBS: Final = 100_000
# Tenants with a priced generation this recent get alerts even without a recorded figure.
RECENT_TENANT_DAYS: Final = 31
HOUR: Final = timedelta(hours=1)
# Usage rows per INSERT: 11 parameters each stays far below asyncpg's 32,767.
STORE_BATCH_ROWS: Final = 1_000

_BILLED = text(
    "SELECT tenant_id, job_id, model, billed_at, estimate_usd_micros, actual_usd_micros"
    " FROM usage_billed_jobs(:provider, :start, :end, :limit)"
)
_TENANTS = text("SELECT tenant_id FROM usage_tenants(:provider, :since)")
# Writes each job's confirmed cost once; returns what moved so provider_spend follows exactly.
# updated_at is left alone: the balance bills a job without completed_at by it.
_CONFIRM = text(
    "UPDATE jobs AS j SET provider_cost_actual_usd_micros = v.amount,"
    " provider_cost_actual_source = v.source, provider_cost_confirmed_at = :now"
    " FROM unnest(CAST(:ids AS uuid[]), CAST(:amounts AS bigint[]), CAST(:sources AS text[]))"
    " AS v(id, amount, source)"
    " WHERE j.id = v.id AND j.tenant_id = :tenant AND j.provider = :provider"
    " AND j.provider_spend_state = 'COMMITTED' AND j.provider_cost_actual_usd_micros IS NULL"
    " RETURNING v.amount - COALESCE(j.provider_cost_estimate_usd_micros, 0) AS delta, v.amount"
)


class ReconciliationFailure(StrEnum):
    # usage_reconciliation_runs.error_code when the cause is not a ProviderError (whose own code
    # is stored).
    TIMEOUT = "TIMEOUT"
    TOO_MANY_JOBS = "TOO_MANY_JOBS"
    TENANT_STEP_FAILED = "TENANT_STEP_FAILED"
    CANCELLED = "CANCELLED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class TooManyBilledJobsError(Exception):
    pass


class UsageSource(Protocol):
    # The provider's usage report for this environment's key (HiggsfieldUsageClient).
    key_ref: str

    async def hourly_usage(self, start: datetime, end: datetime) -> UsageReport: ...


@dataclass(frozen=True, slots=True)
class BilledJob:
    tenant_id: UUID
    job_id: UUID
    model: str
    billed_at: datetime
    estimate_usd_micros: int | None
    actual_usd_micros: int | None


@dataclass(frozen=True, slots=True)
class Confirmation:
    tenant_id: UUID
    job_id: UUID
    amount_usd_micros: int
    source: ActualCostSource


@dataclass(slots=True)
class MatchResult:
    confirmations: list[Confirmation] = field(default_factory=list)
    hours_matched: int = 0
    hours_mismatched: int = 0
    # Mismatched hours where the report counts more than our jobs: usage that isn't ours.
    hours_unexplained: int = 0
    # Confirmations an exact hour would give, not written because the key isn't ours alone.
    confirmations_withheld: int = 0


@dataclass(frozen=True, slots=True)
class _Figures:
    quantity: int
    cost: int
    # None when two rows of the hour disagreed on the price.
    unit_price: int | None
    rows_consistent: bool


@dataclass(slots=True)
class RunSummary:
    run_id: UUID
    status: ReconciliationStatus = ReconciliationStatus.RUNNING
    error_code: str | None = None
    buckets_read: int = 0
    rows_skipped: int = 0
    hours_matched: int = 0
    hours_mismatched: int = 0
    jobs_confirmed: int = 0
    jobs_withheld: int = 0
    confirmed_usd_micros: int = 0
    tenants_failed: int = 0


def floor_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def window(now: datetime, settings: Settings) -> tuple[datetime, datetime]:
    # Whole hours that ended at least the lag ago: [start, end).
    end = floor_hour(now - timedelta(minutes=settings.usage_reconcile_lag_minutes))
    return end - timedelta(hours=settings.usage_reconcile_lookback_hours), end


def has_fixed_price(model: str) -> bool:
    pinned = PINNED_MODELS.get(model)
    return pinned is not None and pinned.price_is_fixed


def _merge(rows: Iterable[UsageRow]) -> dict[tuple[str, datetime], _Figures]:
    # Normally one row per model and hour; several are added up, and a price is kept only when
    # they all state the same one.
    grouped: dict[tuple[str, datetime], list[UsageRow]] = defaultdict(list)
    for row in rows:
        grouped[row.model, row.hour].append(row)
    merged: dict[tuple[str, datetime], _Figures] = {}
    for key, group in grouped.items():
        prices = {row.unit_price_usd_micros for row in group}
        merged[key] = _Figures(
            quantity=sum(row.quantity for row in group),
            cost=sum(row.cost_usd_micros for row in group),
            unit_price=prices.pop() if len(prices) == 1 else None,
            rows_consistent=all(
                row.unit_price_usd_micros * row.quantity == row.cost_usd_micros for row in group
            ),
        )
    return merged


def _confirm(
    model: str,
    figures: Sequence[_Figures],
    jobs: Sequence[BilledJob],
    fixed_price: Callable[[str], bool],
) -> list[Confirmation]:
    pending = [job for job in jobs if job.actual_usd_micros is None]
    if not pending:
        return []
    prices = {f.unit_price for f in figures}
    price = next(iter(prices)) if len(prices) == 1 else None
    if fixed_price(model) and price is not None and all(f.rows_consistent for f in figures):
        return [
            Confirmation(job.tenant_id, job.job_id, price, ActualCostSource.USAGE_FLAT)
            for job in pending
        ]
    if sum(f.quantity for f in figures) == 1 and len(jobs) == 1:
        cost = sum(f.cost for f in figures)
        job = jobs[0]
        return [Confirmation(job.tenant_id, job.job_id, cost, ActualCostSource.USAGE_SINGLE)]
    return []


def match(
    rows: Iterable[UsageRow],
    jobs: Iterable[BilledJob],
    hours: Sequence[datetime],
    *,
    dedicated_key: bool,
    fixed_price: Callable[[str], bool] = has_fixed_price,
) -> MatchResult:
    """Compare the report with our billed jobs, model by model and hour by hour (pure).

    An equal count is not identity: the report counts per key, so an outside request can stand
    in for one of ours that is late or was never billed. Confirmations are kept only when the key
    is ours alone (USAGE_RECONCILE_DEDICATED_KEY) and no hour of the window shows usage our jobs
    don't explain; otherwise they are counted as withheld and every job stays estimated.
    """
    provider = _merge(rows)
    ours: dict[tuple[str, datetime], list[BilledJob]] = defaultdict(list)
    for job in jobs:
        ours[job.model, floor_hour(job.billed_at)].append(job)
    result = MatchResult()
    for model in sorted({key[0] for key in provider} | {key[0] for key in ours}):

        def counts(hour: datetime, model: str = model) -> tuple[int, int]:
            figures = provider.get((model, hour))
            return len(ours.get((model, hour), ())), figures.quantity if figures else 0

        i = 0
        while i < len(hours):
            mine, theirs = counts(hours[i])
            group: list[datetime] = []
            if mine == theirs:
                group = [hours[i]] if mine else []
            elif i + 1 < len(hours):
                mine_next, theirs_next = counts(hours[i + 1])
                if mine + mine_next == theirs + theirs_next:
                    group = [hours[i], hours[i + 1]]
            if group:
                figures = [provider[model, h] for h in group if (model, h) in provider]
                group_jobs = [job for h in group for job in ours.get((model, h), ())]
                result.confirmations += _confirm(model, figures, group_jobs, fixed_price)
                result.hours_matched += len(group)
                i += len(group)
                continue
            if mine or theirs:
                result.hours_mismatched += 1
                if theirs > mine:
                    result.hours_unexplained += 1
                logger.warning(
                    "usage hour mismatch model=%s hour=%s ours=%s provider=%s",
                    model,
                    hours[i].isoformat(),
                    mine,
                    theirs,
                )
            i += 1
    if not dedicated_key or result.hours_unexplained:
        result.confirmations_withheld = len(result.confirmations)
        result.confirmations = []
    return result


async def _start(
    sessions: async_sessionmaker[AsyncSession],
    provider: str,
    key_ref: str,
    span: tuple[datetime, datetime],
    now: datetime,
) -> UUID:
    run_id = uuid4()
    async with sessions() as db:
        db.add(
            UsageReconciliationRun(
                id=run_id,
                provider=provider,
                key_ref=key_ref,
                status=ReconciliationStatus.RUNNING,
                window_start=span[0],
                window_end=span[1],
                started_at=now,
            )
        )
        await db.commit()
    return run_id


async def _finish(sessions: async_sessionmaker[AsyncSession], summary: RunSummary) -> None:
    async with sessions() as db:
        await db.execute(
            update(UsageReconciliationRun)
            .where(UsageReconciliationRun.id == summary.run_id)
            .values(
                status=summary.status,
                error_code=summary.error_code,
                finished_at=func.now(),
                buckets_read=summary.buckets_read,
                rows_skipped=summary.rows_skipped,
                hours_matched=summary.hours_matched,
                hours_mismatched=summary.hours_mismatched,
                jobs_confirmed=summary.jobs_confirmed,
                confirmed_usd_micros=summary.confirmed_usd_micros,
            )
        )
        await db.commit()


async def _store(
    db: AsyncSession, run_id: UUID, provider: str, report: UsageReport, now: datetime
) -> None:
    # Every distinct figure seen is kept; the same figures again only move last_seen_at.
    # Identical rows in one report (split by a dimension not expanded) are one stored figure:
    # one upsert statement may not touch the same row twice. Matching still adds them up.
    distinct = list(dict.fromkeys(report.rows))
    for start in range(0, len(distinct), STORE_BATCH_ROWS):
        # Batched: asyncpg takes at most 32,767 bind parameters per statement (11 per row).
        batch = distinct[start : start + STORE_BATCH_ROWS]
        statement = insert(ProviderUsageBucket).values(
            [
                {
                    "id": uuid4(),
                    "run_id": run_id,
                    "provider": provider,
                    "key_ref": report.key_ref,
                    "model": row.model,
                    "hour": row.hour,
                    "quantity": row.quantity,
                    "unit_price_usd_micros": row.unit_price_usd_micros,
                    "cost_usd_micros": row.cost_usd_micros,
                    "first_seen_at": now,
                    "last_seen_at": now,
                }
                for row in batch
            ]
        )
        await db.execute(
            statement.on_conflict_do_update(
                constraint="uq_provider_usage_buckets_figures",
                set_={"last_seen_at": statement.excluded.last_seen_at},
            )
        )


async def _billed(
    db: AsyncSession, provider: str, span: tuple[datetime, datetime]
) -> list[BilledJob]:
    rows = (
        await db.execute(
            _BILLED,
            {"provider": provider, "start": span[0], "end": span[1], "limit": MAX_BILLED_JOBS},
        )
    ).all()
    if len(rows) >= MAX_BILLED_JOBS:
        raise TooManyBilledJobsError
    return [
        BilledJob(
            tenant_id=row.tenant_id,
            job_id=row.job_id,
            model=row.model or "",
            billed_at=row.billed_at,
            estimate_usd_micros=row.estimate_usd_micros,
            actual_usd_micros=row.actual_usd_micros,
        )
        for row in rows
    ]


async def _apply(
    sessions: async_sessionmaker[AsyncSession],
    provider: str,
    confirmations: Sequence[Confirmation],
    now: datetime,
    summary: RunSummary,
) -> None:
    by_tenant: dict[UUID, list[Confirmation]] = defaultdict(list)
    for confirmation in confirmations:
        by_tenant[confirmation.tenant_id].append(confirmation)
    # One statement per tenant, each in its own transaction: RLS binds one tenant at a time.
    for tenant_id, items in by_tenant.items():
        async with sessions() as db:
            await bind_tenant(db, tenant_id)
            moved = (
                await db.execute(
                    _CONFIRM,
                    {
                        "ids": [c.job_id for c in items],
                        "amounts": [c.amount_usd_micros for c in items],
                        "sources": [c.source.value for c in items],
                        "tenant": tenant_id,
                        "provider": provider,
                        "now": now,
                    },
                )
            ).all()
            delta = sum(int(row.delta) for row in moved)
            if delta:
                await spend.adjust_committed(db, provider, delta)
            await db.commit()
        summary.jobs_confirmed += len(moved)
        summary.confirmed_usd_micros += sum(int(row.amount) for row in moved)


async def _tenant_step(
    sessions: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    run_id: UUID,
    settings: Settings,
    now: datetime,
) -> None:
    provider = usage.provider_name(settings)
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        figures = await usage.balance_figures(db, tenant_id, provider)
        if figures.snapshot is not None and figures.amount is not None:
            db.add(
                UsageBalanceRecord(
                    tenant_id=tenant_id,
                    run_id=run_id,
                    provider=provider,
                    basis=BalanceRecordBasis.COMPUTED,
                    computed_at=now,
                    amount_usd_micros=figures.amount,
                    billed_confirmed_usd_micros=figures.confirmed,
                    billed_estimated_usd_micros=figures.estimated,
                    billed_at_reserve_usd_micros=figures.at_reserve,
                    reserved_usd_micros=figures.reserved,
                    snapshot_as_of=figures.snapshot.as_of,
                    stale=usage.is_stale(
                        usage.snapshot_age_seconds(figures.snapshot.as_of, now),
                        settings.usage_snapshot_max_age_hours,
                    ),
                )
            )
        await billing_alerts.evaluate(db, tenant_id, provider, figures, settings, now)
        await db.commit()


async def _tenants(
    sessions: async_sessionmaker[AsyncSession],
    run_id: UUID,
    settings: Settings,
    now: datetime,
    summary: RunSummary,
) -> None:
    async with sessions() as db:
        rows = await db.execute(
            _TENANTS,
            {
                "provider": usage.provider_name(settings),
                "since": now - timedelta(days=RECENT_TENANT_DAYS),
            },
        )
        tenant_ids = [row.tenant_id for row in rows]
        await db.commit()
    for tenant_id in tenant_ids:
        # One tenant's failure must not hold back the others' balance and alerts.
        try:
            await _tenant_step(sessions, tenant_id, run_id, settings, now)
        except Exception as error:
            logger.exception(
                "usage reconciliation tenant step failed tenant=%s sqlstate=%s",
                tenant_id,
                _sqlstate(error),
            )
            summary.tenants_failed += 1


def _sqlstate(error: BaseException) -> str | None:
    # A database error's SQLSTATE (None for others): tells a grant problem from a lock timeout.
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    return state if isinstance(state, str) else None


def _hours(span: tuple[datetime, datetime]) -> list[datetime]:
    count = int((span[1] - span[0]) / HOUR)
    return [span[0] + HOUR * n for n in range(count)]


async def reconcile(
    sessions: async_sessionmaker[AsyncSession],
    client: UsageSource,
    settings: Settings,
    now: datetime | None = None,
) -> RunSummary:
    """One reconciliation run. Returns its summary; the run row records the same.

    A provider failure, a timeout or too many jobs fails the run before anything is confirmed;
    the next run reads the same hours again.
    """
    now = now or datetime.now(UTC)
    provider = usage.provider_name(settings)
    span = window(now, settings)
    summary = RunSummary(run_id=await _start(sessions, provider, client.key_ref, span, now))
    try:
        await _reconcile(sessions, client, settings, now, span, summary)
    except asyncio.CancelledError:
        summary.status, summary.error_code = (
            ReconciliationStatus.FAILED,
            ReconciliationFailure.CANCELLED,
        )
        await asyncio.shield(_finish(sessions, summary))
        raise
    except ProviderError as error:
        logger.warning("usage reconciliation failed run=%s code=%s", summary.run_id, error.code)
        summary.status, summary.error_code = ReconciliationStatus.FAILED, error.code
    except TimeoutError:
        logger.warning("usage reconciliation timed out run=%s", summary.run_id)
        summary.status, summary.error_code = (
            ReconciliationStatus.FAILED,
            ReconciliationFailure.TIMEOUT,
        )
    except TooManyBilledJobsError:
        logger.error("usage reconciliation window holds too many jobs run=%s", summary.run_id)
        summary.status = ReconciliationStatus.FAILED
        summary.error_code = ReconciliationFailure.TOO_MANY_JOBS
    except Exception as error:
        logger.exception(
            "usage reconciliation crashed run=%s sqlstate=%s", summary.run_id, _sqlstate(error)
        )
        summary.status = ReconciliationStatus.FAILED
        summary.error_code = ReconciliationFailure.INTERNAL_ERROR
        await _finish(sessions, summary)
        raise
    await _finish(sessions, summary)
    logger.info(
        "usage reconciliation finished run=%s status=%s matched=%s mismatched=%s confirmed=%s "
        "withheld=%s skipped=%s tenants_failed=%s",
        summary.run_id,
        summary.status.value,
        summary.hours_matched,
        summary.hours_mismatched,
        summary.jobs_confirmed,
        summary.jobs_withheld,
        summary.rows_skipped,
        summary.tenants_failed,
    )
    return summary


async def _reconcile(
    sessions: async_sessionmaker[AsyncSession],
    client: UsageSource,
    settings: Settings,
    now: datetime,
    span: tuple[datetime, datetime],
    summary: RunSummary,
) -> None:
    provider = usage.provider_name(settings)
    # No transaction is open during the provider call.
    async with asyncio.timeout(settings.usage_reconcile_timeout_seconds):
        report = await client.hourly_usage(*span)
    summary.buckets_read, summary.rows_skipped = report.buckets, report.skipped
    async with sessions() as db:
        await _store(db, summary.run_id, provider, report, now)
        jobs = await _billed(db, provider, span)
        await db.commit()
    result = match(
        report.rows, jobs, _hours(span), dedicated_key=settings.usage_reconcile_dedicated_key
    )
    summary.hours_matched, summary.hours_mismatched = result.hours_matched, result.hours_mismatched
    summary.jobs_withheld = result.confirmations_withheld
    await _apply(sessions, provider, result.confirmations, now, summary)
    await _tenants(sessions, summary.run_id, settings, now, summary)
    if summary.tenants_failed:
        summary.status = ReconciliationStatus.FAILED
        summary.error_code = ReconciliationFailure.TENANT_STEP_FAILED
    else:
        summary.status = ReconciliationStatus.SUCCEEDED
