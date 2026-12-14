"""Generation analytics: image jobs, their credits, stored outputs and provider spend.

Counts come from jobs (one row per accepted generation, made once per Idempotency-Key) and
their credit reservations and assets, so retried requests and redelivered worker events add
nothing. Spend comes from the NRC-6 spend ledger state on each job, so it reconciles with
provider_spend. Cost per usable output divides that spend by the generated assets whose latest
image validation run (NRC-8) passed. Confirmed billed amounts wait on NRC-42.
"""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from sqlalchemy import (
    CTE,
    ColumnElement,
    Integer,
    RowMapping,
    SQLColumnExpression,
    and_,
    cast,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Capability
from app.models import Asset, Creative, CreditReservation, Job, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.models.jobs import ReservationState, SpendState
from app.schemas.analytics import (
    AnalyticsSource,
    CostPerUsableOutput,
    CreditTotals,
    DurationStats,
    FailureCodeCount,
    GenerationAnalytics,
    GenerationDay,
    GenerationSpend,
    GenerationTotals,
    ModelUsage,
    SpendByModel,
    StateCount,
    Unavailable,
    UnavailableReason,
)
from app.schemas.jobs import JobKind
from app.services.analytics.common import (
    Scope,
    every_day,
    live_source,
    rate,
    unavailable,
    usd_from_micros,
)

TOP_FAILURE_CODES: Final = 10
TOP_MODELS: Final = 20
SETTLED_JOB_STATES: Final = (
    ExecutionState.SUCCEEDED,
    ExecutionState.FAILED,
    ExecutionState.CANCELLED,
)
IN_PROGRESS_STATES: Final = (
    ExecutionState.QUEUED,
    ExecutionState.RUNNING,
    ExecutionState.WAITING_PROVIDER,
    ExecutionState.CANCEL_REQUESTED,
)
OUTSTANDING_RESERVATIONS: Final = (ReservationState.RESERVED, ReservationState.HELD)
# The spend totals, each summed in micro-USD and sent as <name>_usd.
SPEND_AMOUNTS: Final = ("ledger_committed", "provider_reported", "estimate_only", "reserved")


def _jobs_in_scope(scope: Scope) -> CTE:
    # One row per image job of the caller's studies created inside the window.
    return (
        select(
            Job.id,
            Job.state,
            Job.attempt_count,
            Job.provider,
            Job.model,
            Job.failure_code,
            Job.provider_spend_state,
            Job.provider_cost_estimate_usd_micros.label("estimate"),
            Job.provider_cost_actual_usd_micros.label("actual"),
            Job.created_at,
            Job.updated_at,
            Job.completed_at,
            scope.local_day(Job.created_at).label("day"),
        )
        .join(Creative, and_(Creative.tenant_id == Job.tenant_id, Creative.id == Job.creative_id))
        .where(
            *scope.creative_filter(),
            Job.tenant_id == scope.ctx.tenant_id,
            Job.kind == JobKind.IMAGE_GENERATION.value,
            scope.in_window(Job.created_at),
        )
        .cte("jobs_in_scope")
    )


def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    return func.count().filter(condition)


def _total(value: SQLColumnExpression[int], condition: ColumnElement[bool]) -> ColumnElement[int]:
    # SUM over no rows is NULL; a filtered total of nothing is a real 0 here.
    return func.coalesce(func.sum(value).filter(condition), 0)


async def generation_analytics(db: AsyncSession, scope: Scope) -> GenerationAnalytics:
    jobs = _jobs_in_scope(scope)
    state_counts = await _state_counts(db, jobs)
    totals_row = (
        await db.execute(
            select(
                func.coalesce(func.sum(jobs.c.attempt_count), 0).label("failed_attempts"),
                _count(jobs.c.attempt_count > 0).label("jobs_with_failed_attempts"),
                func.max(jobs.c.updated_at).label("latest"),
            )
        )
    ).one()
    asset_row = (
        await db.execute(
            select(func.count(Asset.id), func.max(Asset.created_at)).join(
                jobs, and_(Asset.job_id == jobs.c.id, Asset.tenant_id == scope.ctx.tenant_id)
            )
        )
    ).one()
    succeeded = state_counts[ExecutionState.SUCCEEDED]
    failed = state_counts[ExecutionState.FAILED]
    totals = GenerationTotals(
        jobs=sum(state_counts.values()),
        succeeded=succeeded,
        failed=failed,
        cancelled=state_counts[ExecutionState.CANCELLED],
        unknown=state_counts[ExecutionState.UNKNOWN],
        needs_review=state_counts[ExecutionState.NEEDS_REVIEW],
        in_progress=sum(state_counts[state] for state in IN_PROGRESS_STATES),
        failed_attempts=totals_row.failed_attempts,
        jobs_with_failed_attempts=totals_row.jobs_with_failed_attempts,
        success_rate=rate(succeeded, succeeded + failed),
        assets_generated=asset_row[0],
    )
    credits, credits_latest = await _credits(db, scope, jobs)
    unsettled_jobs = totals.jobs - sum(state_counts[state] for state in SETTLED_JOB_STATES)
    return GenerationAnalytics(
        window=scope.window,
        sources=[
            live_source(scope, AnalyticsSource.JOBS, totals_row.latest, unsettled_jobs),
            live_source(
                scope,
                AnalyticsSource.CREDIT_RESERVATIONS,
                credits_latest,
                credits.reserved + credits.held,
            ),
            # Assets are immutable: nothing to settle.
            live_source(scope, AnalyticsSource.ASSETS, asset_row[1], 0),
        ],
        totals=totals,
        by_state=[StateCount(state=state, jobs=count) for state, count in state_counts.items()],
        durations=await _durations(db, jobs),
        top_failure_codes=await _failure_codes(db, jobs),
        by_model=await _models(db, jobs),
        daily=await _daily(db, scope, jobs),
        credits=credits,
        spend=await _spend(db, scope, jobs),
    )


async def _state_counts(db: AsyncSession, jobs: CTE) -> dict[ExecutionState, int]:
    # Every state, in enum order, zeros included: the scope was read, so 0 is a real count.
    row = (
        await db.execute(
            select(*(_count(jobs.c.state == state).label(state.value) for state in ExecutionState))
        )
    ).one()
    return {state: row._mapping[state.value] for state in ExecutionState}


async def _durations(db: AsyncSession, jobs: CTE) -> DurationStats:
    elapsed_ms = func.extract("epoch", jobs.c.completed_at - jobs.c.created_at) * 1000
    finished = (jobs.c.state == ExecutionState.SUCCEEDED) & jobs.c.completed_at.is_not(None)
    row = (
        await db.execute(
            select(
                _count(finished).label("sample"),
                cast(func.round(func.avg(elapsed_ms).filter(finished)), Integer).label("mean"),
                cast(
                    func.round(func.percentile_cont(0.5).within_group(elapsed_ms).filter(finished)),
                    Integer,
                ).label("p50"),
                cast(
                    func.round(
                        func.percentile_cont(0.95).within_group(elapsed_ms).filter(finished)
                    ),
                    Integer,
                ).label("p95"),
                cast(func.round(func.max(elapsed_ms).filter(finished)), Integer).label("max"),
            )
        )
    ).one()
    return DurationStats(
        sample_jobs=row.sample, mean_ms=row.mean, p50_ms=row.p50, p95_ms=row.p95, max_ms=row.max
    )


async def _failure_codes(db: AsyncSession, jobs: CTE) -> list[FailureCodeCount]:
    jobs_count = func.count().label("jobs")
    rows = await db.execute(
        select(jobs.c.failure_code, jobs_count)
        .where(jobs.c.failure_code.is_not(None))
        .group_by(jobs.c.failure_code)
        .order_by(jobs_count.desc(), jobs.c.failure_code)
        .limit(TOP_FAILURE_CODES)
    )
    return [FailureCodeCount(failure_code=code, jobs=count) for code, count in rows]


async def _models(db: AsyncSession, jobs: CTE) -> list[ModelUsage]:
    jobs_count = func.count().label("jobs")
    rows = await db.execute(
        select(
            jobs.c.provider,
            jobs.c.model,
            jobs_count,
            _count(jobs.c.state == ExecutionState.SUCCEEDED).label("succeeded"),
            _count(jobs.c.state == ExecutionState.FAILED).label("failed"),
            _count(jobs.c.state == ExecutionState.UNKNOWN).label("unknown"),
        )
        .group_by(jobs.c.provider, jobs.c.model)
        .order_by(jobs_count.desc(), jobs.c.provider, jobs.c.model)
        .limit(TOP_MODELS)
    )
    return [ModelUsage.model_validate(row, from_attributes=True) for row in rows]


async def _daily(db: AsyncSession, scope: Scope, jobs: CTE) -> list[GenerationDay]:
    rows = await db.execute(
        select(
            jobs.c.day,
            func.count().label("jobs"),
            _count(jobs.c.state == ExecutionState.SUCCEEDED).label("succeeded"),
            _count(jobs.c.state == ExecutionState.FAILED).label("failed"),
        )
        .group_by(jobs.c.day)
        .order_by(jobs.c.day)
    )
    by_day = {row.day: row for row in rows}
    return [
        GenerationDay(day=day, jobs=row.jobs, succeeded=row.succeeded, failed=row.failed)
        if (row := by_day.get(day)) is not None
        else GenerationDay(day=day, jobs=0, succeeded=0, failed=0)
        for day in every_day(scope.window)
    ]


async def _credits(
    db: AsyncSession, scope: Scope, jobs: CTE
) -> tuple[CreditTotals, datetime | None]:
    reservation = CreditReservation
    row = (
        await db.execute(
            select(
                func.count().label("reservations"),
                _count(reservation.state == ReservationState.RESERVED).label("reserved"),
                _count(reservation.state == ReservationState.HELD).label("held"),
                _count(reservation.state == ReservationState.COMMITTED).label("committed"),
                _count(reservation.state == ReservationState.RELEASED).label("released"),
                func.coalesce(func.sum(reservation.units_reserved), 0).label("units_reserved"),
                func.coalesce(func.sum(reservation.units_committed), 0).label("units_committed"),
                _total(
                    reservation.units_reserved, reservation.state.in_(OUTSTANDING_RESERVATIONS)
                ).label("units_outstanding"),
                func.max(reservation.updated_at).label("latest"),
            ).join(
                jobs,
                and_(reservation.job_id == jobs.c.id, reservation.tenant_id == scope.ctx.tenant_id),
            )
        )
    ).one()
    credits = CreditTotals(
        reservations=row.reservations,
        reserved=row.reserved,
        held=row.held,
        committed=row.committed,
        released=row.released,
        units_reserved=row.units_reserved,
        units_committed=row.units_committed,
        units_outstanding=row.units_outstanding,
    )
    return credits, row.latest


def _spend_columns(jobs: CTE) -> list[ColumnElement[int]]:
    # The same rule as app.services.spend.settle: a committed job counts its stated cost, or
    # its estimate when the provider stated none; a missing estimate counts 0.
    committed = jobs.c.provider_spend_state == SpendState.COMMITTED
    reported = committed & jobs.c.actual.is_not(None)
    estimate_only = committed & jobs.c.actual.is_(None)
    reserved = jobs.c.provider_spend_state == SpendState.RESERVED
    # Summed as integer micro-USD (the ledger's unit); converted to USD only for the response.
    return [
        _total(func.coalesce(jobs.c.actual, jobs.c.estimate, 0), committed).label(
            "ledger_committed"
        ),
        _total(jobs.c.actual, reported).label("provider_reported"),
        _total(func.coalesce(jobs.c.estimate, 0), estimate_only).label("estimate_only"),
        _total(func.coalesce(jobs.c.estimate, 0), reserved).label("reserved"),
    ]


def _usd_amounts(row: RowMapping) -> dict[str, Decimal]:
    # Each *_usd response field from its micro-USD total, exactly (no float on the way). SUM of
    # bigint comes back as a numeric Decimal whose exponent varies (8E+4), so it is made an int
    # first; a sum of whole micro-USD is always whole.
    return {f"{name}_usd": usd_from_micros(int(row[name])) for name in SPEND_AMOUNTS}


async def _spend(db: AsyncSession, scope: Scope, jobs: CTE) -> GenerationSpend | Unavailable:
    if Capability.SPEND_READ not in scope.ctx.capabilities:
        return unavailable(
            UnavailableReason.NOT_PERMITTED, "Provider spend is shown to tenant admins only."
        )
    state = jobs.c.provider_spend_state
    actual = jobs.c.actual
    row = (
        await db.execute(
            select(
                *_spend_columns(jobs),
                _count(state == SpendState.COMMITTED).label("ledger_committed_jobs"),
                _count((state == SpendState.COMMITTED) & actual.is_not(None)).label(
                    "provider_reported_jobs"
                ),
                _count((state == SpendState.COMMITTED) & actual.is_(None)).label(
                    "estimate_only_jobs"
                ),
                _count(state == SpendState.RESERVED).label("reserved_jobs"),
                _count(state == SpendState.RELEASED).label("released_jobs"),
                _count(state.is_(None)).label("unreserved_jobs"),
            )
        )
    ).one()
    committed_total = func.coalesce(
        func.sum(func.coalesce(actual, jobs.c.estimate, 0)).filter(state == SpendState.COMMITTED),
        0,
    )
    by_model = await db.execute(
        select(jobs.c.provider, jobs.c.model, *_spend_columns(jobs))
        .where(state.is_not(None))
        .group_by(jobs.c.provider, jobs.c.model)
        .order_by(committed_total.desc(), jobs.c.provider, jobs.c.model)
        .limit(TOP_MODELS)
    )
    return GenerationSpend(
        **_usd_amounts(row._mapping),
        ledger_committed_jobs=row.ledger_committed_jobs,
        provider_reported_jobs=row.provider_reported_jobs,
        estimate_only_jobs=row.estimate_only_jobs,
        reserved_jobs=row.reserved_jobs,
        released_jobs=row.released_jobs,
        unreserved_jobs=row.unreserved_jobs,
        by_model=[
            SpendByModel(provider=model.provider, model=model.model, **_usd_amounts(model._mapping))
            for model in by_model
        ],
        confirmed_billed=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Confirmed billed amounts come from the usage ledger and provider reconciliation.",
            "NRC-42",
        ),
        cost_per_usable_output=await _cost_per_usable_output(
            db, scope, jobs, int(row.ledger_committed)
        ),
    )


async def _cost_per_usable_output(
    db: AsyncSession, scope: Scope, jobs: CTE, committed_micros: int
) -> CostPerUsableOutput:
    # The latest finished image run of each generated asset in scope, read under the caller's
    # tenant (DISTINCT ON keeps one row per asset, so re-checks and copied runs never add one).
    tenant_id = scope.ctx.tenant_id
    generated = (
        select(Asset.id)
        .join(jobs, Asset.job_id == jobs.c.id)
        .where(Asset.tenant_id == tenant_id)
        .subquery("generated")
    )
    latest = (
        select(ValidationRun.asset_id, ValidationRun.outcome)
        .ext(distinct_on(ValidationRun.asset_id))
        .join(generated, ValidationRun.asset_id == generated.c.id)
        .where(
            ValidationRun.tenant_id == tenant_id,
            ValidationRun.input_kind == ValidationInputKind.IMAGE,
            ValidationRun.outcome.is_not(None),
        )
        .order_by(ValidationRun.asset_id, ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .subquery("latest_image_runs")
    )
    usable = await db.scalar(
        select(func.count()).select_from(latest).where(latest.c.outcome == Outcome.PASS)
    )
    if not usable:
        return CostPerUsableOutput(usable_outputs=0, cost_usd=None)
    # Whole micro-USD, rounded half up here only; the 28-digit quotient is far finer than that.
    per_output = (Decimal(committed_micros) / usable).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return CostPerUsableOutput(usable_outputs=usable, cost_usd=usd_from_micros(int(per_output)))
