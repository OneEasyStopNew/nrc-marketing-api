"""Generation usage, balance and prices for the Usage page (NRC-42, NRC-62).

The image provider (Higgsfield) runs on a prepaid USD balance that is topped up only in its own
console, and its API reports neither the balance nor a way to add funds. So:

* the balance is the last figure an administrator recorded from the console (SNAPSHOT), plus any
  top-ups recorded after it, less every generation the module billed since. It is LIVE in the
  sense the web uses (current as far as the module can know) with basis LEDGER, and the starting
  figure is returned with it so the page can say where it came from;
* each attempt is one generation job with its own estimate, reservation and outcome, from the
  NRC-6 spend ledger on the job, so the figures reconcile with analytics (NRC-45);
* prices are the approved models' pinned estimates (GET /generation-models), per image.

Every query runs under the caller's tenant (RLS plus an explicit tenant filter); attempts are also
limited to the caller's studies.
"""

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import ColumnElement, Row, Subquery, and_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import FieldValidationError
from app.models import Asset, Creative, Job, ProviderBalanceEntry, Study, UsageBalanceRecord
from app.models.enums import EstimateBasis, ExecutionState
from app.models.jobs import SpendState
from app.models.usage import BalanceEntryKind
from app.schemas.jobs import JobKind
from app.schemas.usage import (
    Attempt,
    AttemptOutcome,
    AttemptPage,
    AttemptSettings,
    AttemptStatus,
    AttemptTotals,
    Balance,
    BalanceBasis,
    BalanceEntryCreate,
    BalanceEntryList,
    BalanceEntryRead,
    BalanceSnapshotRead,
    BalanceSource,
    ConfirmedFrom,
    Price,
    PriceList,
)
from app.services import allocations
from app.services.analytics.common import usd_from_micros
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.spend import usd_micros

PAGE_SIZE_MAX: Final = 200
ENTRIES_SHOWN: Final = 50
# A figure may be dated a little ahead of the server clock (clock skew), never further.
FUTURE_SKEW: Final = timedelta(minutes=5)
# The longest range one attempts request may cover, so a statement query stays bounded.
MAX_RANGE_DAYS: Final = 366


def provider_name(settings: Settings) -> str:
    # The provider generation is billed to here: only live mode spends real money.
    return "higgsfield" if settings.generation_mode == "live" else "simulator"


def _billed_micros() -> ColumnElement[int]:
    # A committed job's cost: what the provider reported, else its exact estimate.
    return func.coalesce(Job.provider_cost_actual_usd_micros, Job.provider_cost_estimate_usd_micros)


def _confirmed() -> ColumnElement[bool]:
    # The provider reported this job's cost itself.
    return Job.provider_cost_actual_usd_micros.is_not(None)


def _at_reserve() -> ColumnElement[bool]:
    # Counted at the configured reserve: the provider quoted no dollar price and reported no cost.
    return and_(
        Job.provider_cost_actual_usd_micros.is_(None),
        Job.provider_estimate_basis == EstimateBasis.RESERVE_CEILING,
    )


def snapshot_age_seconds(as_of: datetime, now: datetime) -> int:
    # Never negative: a figure dated slightly ahead of the server clock is zero seconds old.
    return max(0, int((now - as_of).total_seconds()))


def is_stale(age_seconds: int, max_age_hours: int) -> bool:
    # Exactly at the limit is still fresh; one second over is stale.
    return age_seconds > max_age_hours * 3600


# ---- Balance


@dataclass(frozen=True, slots=True)
class BalanceFigures:
    """One tenant's balance figures in micro-USD, as GET /usage/balance and the hourly
    reconciliation (its COMPUTED record) both read them."""

    reserved: int
    # The latest console figure; None when nothing is recorded.
    snapshot: ProviderBalanceEntry | None
    top_ups: int = 0
    last_top_up: datetime | None = None
    billed: int = 0
    last_billed: datetime | None = None
    confirmed: int = 0
    at_reserve: int = 0
    # Billed generations since the figure with no provider-confirmed cost yet.
    unconfirmed: int = 0

    @property
    def amount(self) -> int | None:
        # Signed: the API floors it at zero, a computed record keeps it as is.
        if self.snapshot is None:
            return None
        return self.snapshot.amount_usd_micros + self.top_ups - self.billed

    @property
    def estimated(self) -> int:
        return self.billed - self.confirmed - self.at_reserve

    @property
    def as_of(self) -> datetime | None:
        # The latest figure the amount includes: the console figure, a top-up or a billed job.
        if self.snapshot is None:
            return None
        return max(
            t for t in (self.snapshot.as_of, self.last_top_up, self.last_billed) if t is not None
        )

    def available_to_spend(self, safety_reserve: int) -> int | None:
        # The balance (floored at zero) less what running generations hold and the safety reserve.
        amount = self.amount
        if amount is None:
            return None
        return max(0, max(0, amount) - self.reserved - safety_reserve)


async def balance_figures(db: AsyncSession, tenant_id: UUID, provider: str) -> BalanceFigures:
    reserved = await db.scalar(
        select(func.coalesce(func.sum(Job.provider_cost_estimate_usd_micros), 0)).where(
            Job.tenant_id == tenant_id,
            Job.provider == provider,
            Job.provider_spend_state == SpendState.RESERVED,
        )
    )
    snapshot = (
        await db.execute(
            select(ProviderBalanceEntry)
            .where(
                ProviderBalanceEntry.tenant_id == tenant_id,
                ProviderBalanceEntry.provider == provider,
                ProviderBalanceEntry.kind == BalanceEntryKind.SNAPSHOT,
            )
            .order_by(ProviderBalanceEntry.as_of.desc(), ProviderBalanceEntry.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if snapshot is None:
        return BalanceFigures(reserved=int(reserved or 0), snapshot=None)
    top_ups = (
        await db.execute(
            select(
                func.coalesce(func.sum(ProviderBalanceEntry.amount_usd_micros), 0),
                func.max(ProviderBalanceEntry.as_of),
            ).where(
                ProviderBalanceEntry.tenant_id == tenant_id,
                ProviderBalanceEntry.provider == provider,
                ProviderBalanceEntry.kind == BalanceEntryKind.TOP_UP,
                ProviderBalanceEntry.as_of > snapshot.as_of,
            )
        )
    ).one()
    billed_at = func.coalesce(Job.completed_at, Job.updated_at)
    billed = (
        await db.execute(
            select(
                func.coalesce(func.sum(_billed_micros()), 0),
                func.max(billed_at),
                func.coalesce(func.sum(_billed_micros()).filter(_confirmed()), 0),
                func.coalesce(func.sum(_billed_micros()).filter(_at_reserve()), 0),
                func.count().filter(~_confirmed()),
            ).where(
                Job.tenant_id == tenant_id,
                Job.provider == provider,
                Job.provider_spend_state == SpendState.COMMITTED,
                billed_at > snapshot.as_of,
            )
        )
    ).one()
    return BalanceFigures(
        reserved=int(reserved or 0),
        snapshot=snapshot,
        top_ups=int(top_ups[0]),
        last_top_up=top_ups[1],
        billed=int(billed[0]),
        last_billed=billed[1],
        confirmed=int(billed[2]),
        at_reserve=int(billed[3]),
        unconfirmed=int(billed[4]),
    )


async def _reconciled_at(db: AsyncSession, tenant_id: UUID, provider: str) -> datetime | None:
    # When a usage reconciliation run last computed this tenant's balance (NRC-42).
    return await db.scalar(
        select(func.max(UsageBalanceRecord.computed_at)).where(
            UsageBalanceRecord.tenant_id == tenant_id, UsageBalanceRecord.provider == provider
        )
    )


async def balance(
    db: AsyncSession, ctx: TenantContext, settings: Settings, now: datetime
) -> Balance:
    provider = provider_name(settings)
    figures = await balance_figures(db, ctx.tenant_id, provider)
    snapshot = figures.snapshot
    reserved_usd = usd_from_micros(figures.reserved)
    low_threshold = usd_from_micros(usd_micros(settings.usage_low_balance_usd))
    safety_micros = usd_micros(settings.usage_safety_reserve_usd)
    recharge_url = None if settings.usage_recharge_url is None else str(settings.usage_recharge_url)
    reconciled_at = await _reconciled_at(db, ctx.tenant_id, provider)
    allocation = allocations.for_balance(await allocations.use(db, ctx.tenant_id, provider, now))
    if snapshot is None:
        return Balance(
            provider=provider,
            reserved=reserved_usd,
            allocation=allocation,
            low_threshold=low_threshold,
            recharge_url=recharge_url,
            reconciled_at=reconciled_at,
            unconfirmed_since_snapshot=0,
            source=BalanceSource.UNAVAILABLE,
            amount=None,
            as_of=None,
            basis=None,
            snapshot=None,
            billed_since_snapshot=usd_from_micros(0),
            top_ups_since_snapshot=usd_from_micros(0),
            billed_confirmed_since_snapshot=usd_from_micros(0),
            billed_estimated_since_snapshot=usd_from_micros(0),
            billed_at_reserve_since_snapshot=usd_from_micros(0),
            snapshot_age_seconds=None,
            stale=None,
            safety_reserve=usd_from_micros(safety_micros),
            available_to_spend=None,
        )
    top_up_micros, billed_micros = figures.top_ups, figures.billed
    confirmed_micros, reserve_micros = figures.confirmed, figures.at_reserve
    amount = max(0, figures.amount or 0)
    age = snapshot_age_seconds(snapshot.as_of, now)
    return Balance(
        source=BalanceSource.LIVE,
        amount=usd_from_micros(amount),
        as_of=figures.as_of,
        basis=BalanceBasis.LEDGER,
        snapshot=BalanceSnapshotRead(
            amount=usd_from_micros(snapshot.amount_usd_micros),
            as_of=snapshot.as_of,
            recorded_by=snapshot.recorded_by,
        ),
        billed_since_snapshot=usd_from_micros(billed_micros),
        top_ups_since_snapshot=usd_from_micros(top_up_micros),
        provider=provider,
        reserved=reserved_usd,
        allocation=allocation,
        low_threshold=low_threshold,
        recharge_url=recharge_url,
        reconciled_at=reconciled_at,
        unconfirmed_since_snapshot=figures.unconfirmed,
        billed_confirmed_since_snapshot=usd_from_micros(confirmed_micros),
        billed_estimated_since_snapshot=usd_from_micros(
            billed_micros - confirmed_micros - reserve_micros
        ),
        billed_at_reserve_since_snapshot=usd_from_micros(reserve_micros),
        snapshot_age_seconds=age,
        stale=is_stale(age, settings.usage_snapshot_max_age_hours),
        safety_reserve=usd_from_micros(safety_micros),
        available_to_spend=usd_from_micros(figures.available_to_spend(safety_micros) or 0),
    )


def _entry_read(entry: ProviderBalanceEntry) -> BalanceEntryRead:
    return BalanceEntryRead(
        id=entry.id,
        provider=entry.provider,
        kind=entry.kind,
        amount=usd_from_micros(entry.amount_usd_micros),
        as_of=entry.as_of,
        note=entry.note,
        recorded_by=entry.recorded_by,
        created_at=entry.created_at,
    )


async def record_entry(
    db: AsyncSession,
    ctx: TenantContext,
    data: BalanceEntryCreate,
    settings: Settings,
    now: datetime,
) -> BalanceEntryRead:
    """Record a console figure or a top-up. Insert-only; a correction is a new SNAPSHOT.

    Raises:
        FieldValidationError: as_of is in the future.
    """
    as_of = data.as_of or now
    if as_of > now + FUTURE_SKEW:
        raise FieldValidationError("as_of", "Must not be in the future.", "value_error.future")
    entry = ProviderBalanceEntry(
        tenant_id=ctx.tenant_id,
        provider=provider_name(settings),
        kind=data.kind,
        amount_usd_micros=usd_micros(data.amount),
        as_of=as_of,
        note=data.note,
        recorded_by=ctx.principal.sub,
    )
    db.add(entry)
    await db.flush()
    await db.refresh(entry)
    read = _entry_read(entry)
    await db.commit()
    return read


async def list_entries(
    db: AsyncSession, ctx: TenantContext, settings: Settings
) -> BalanceEntryList:
    rows = (
        await db.execute(
            select(ProviderBalanceEntry)
            .where(
                ProviderBalanceEntry.tenant_id == ctx.tenant_id,
                ProviderBalanceEntry.provider == provider_name(settings),
            )
            .order_by(ProviderBalanceEntry.as_of.desc(), ProviderBalanceEntry.created_at.desc())
            .limit(ENTRIES_SHOWN)
        )
    ).scalars()
    return BalanceEntryList(items=[_entry_read(row) for row in rows])


# ---- Attempts


@dataclass(frozen=True, slots=True)
class AttemptFilter:
    from_date: date | None = None
    to_date: date | None = None
    model: str | None = None
    creative_id: UUID | None = None
    cursor: str | None = None
    limit: int = 50


def _encode_cursor(created_at: datetime, job_id: UUID) -> str:
    raw = f"{created_at.isoformat()}|{job_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        when, job_id = raw.split("|", 1)
        parsed = datetime.fromisoformat(when)
        if parsed.tzinfo is None:
            raise ValueError("naive")
        return parsed, UUID(job_id)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise FieldValidationError("cursor", "Not a cursor from this list.", "value_error") from exc


def _status() -> ColumnElement[str]:
    return case(
        (
            and_(
                Job.provider_spend_state == SpendState.RESERVED,
                Job.state == ExecutionState.UNKNOWN,
            ),
            literal(AttemptStatus.UNKNOWN.value),
        ),
        (Job.provider_spend_state == SpendState.RESERVED, literal(AttemptStatus.RESERVED.value)),
        (Job.provider_spend_state == SpendState.COMMITTED, literal(AttemptStatus.CONFIRMED.value)),
        # Released after it reached the provider: nothing billed, any hold returned (refunded).
        (Job.provider_request_id.is_not(None), literal(AttemptStatus.REFUNDED.value)),
        else_=literal(AttemptStatus.FAILED.value),
    )


def _attempt_rows(ctx: TenantContext, flt: AttemptFilter) -> Subquery:
    status = _status().label("status")
    newer = aliased(Job)
    # A later successful generation of the same draft version replaced this one's image.
    replaced = (
        select(newer.id)
        .join(Asset, and_(Asset.tenant_id == newer.tenant_id, Asset.job_id == newer.id))
        .where(
            newer.tenant_id == Job.tenant_id,
            newer.creative_id == Job.creative_id,
            newer.creative_version == Job.creative_version,
            newer.state == ExecutionState.SUCCEEDED,
            or_(
                newer.created_at > Job.created_at,
                and_(newer.created_at == Job.created_at, newer.id > Job.id),
            ),
        )
        .exists()
    )
    has_output = (
        select(Asset.id).where(Asset.tenant_id == Job.tenant_id, Asset.job_id == Job.id).exists()
    )
    outcome = case(
        (~has_output, literal(AttemptOutcome.NO_OUTPUT.value)),
        (replaced, literal(AttemptOutcome.REPLACED.value)),
        else_=literal(AttemptOutcome.USED.value),
    ).label("outcome")
    conditions = [
        Job.tenant_id == ctx.tenant_id,
        Creative.study_id.in_(ctx.study_ids),
        Job.kind == JobKind.IMAGE_GENERATION.value,
        # Only paid attempts: a job is in the spend ledger once it was priced and reserved.
        Job.provider_spend_state.is_not(None),
        Job.provider_cost_estimate_usd_micros.is_not(None),
    ]
    if flt.from_date is not None:
        conditions.append(Job.created_at >= datetime.combine(flt.from_date, time(), UTC))
    if flt.to_date is not None:
        end = datetime.combine(flt.to_date + timedelta(days=1), time(), UTC)
        conditions.append(Job.created_at < end)
    if flt.model:
        conditions.append(Job.model == flt.model)
    if flt.creative_id is not None:
        conditions.append(Job.creative_id == flt.creative_id)
    return (
        select(
            Job.id,
            Job.created_at,
            Job.creative_id,
            Job.creative_version,
            Job.model,
            Job.state,
            Job.created_by,
            Job.completed_at,
            Job.updated_at,
            Job.provider_cost_estimate_usd_micros.label("estimate"),
            Job.provider_cost_actual_usd_micros.label("actual"),
            Job.provider_cost_confirmed_at.label("confirmed_at"),
            Study.title.label("study_title"),
            status,
            outcome,
        )
        .join(Creative, and_(Creative.tenant_id == Job.tenant_id, Creative.id == Job.creative_id))
        .join(Study, and_(Study.tenant_id == Creative.tenant_id, Study.id == Creative.study_id))
        .where(*conditions)
        .subquery("attempts")
    )


def _check_range(flt: AttemptFilter) -> None:
    if flt.from_date and flt.to_date:
        if flt.to_date < flt.from_date:
            raise FieldValidationError("to", "Must not be before from.", "value_error")
        if (flt.to_date - flt.from_date).days >= MAX_RANGE_DAYS:
            raise FieldValidationError(
                "to", f"The range must be at most {MAX_RANGE_DAYS} days.", "value_error"
            )


def _attempt(row: Row[Any]) -> Attempt:
    status = AttemptStatus(row.status)
    pinned = PINNED_MODELS.get(row.model or "")
    estimate = row.estimate or 0
    confirmed = refunded = reconciled = confirmed_from = None
    if status is AttemptStatus.CONFIRMED:
        confirmed = usd_from_micros(row.actual if row.actual is not None else estimate)
        reported = row.actual is not None
        confirmed_from = ConfirmedFrom.PROVIDER if reported else ConfirmedFrom.ESTIMATE
        # When the usage report confirmed the cost, else when the job was billed.
        reconciled = row.confirmed_at or row.completed_at or row.updated_at
    elif status is AttemptStatus.REFUNDED:
        refunded = usd_from_micros(estimate)
        reconciled = row.completed_at or row.updated_at
    return Attempt(
        attempt_id=row.id,
        created_at=row.created_at,
        creative_id=row.creative_id,
        creative_version=row.creative_version,
        study_title=row.study_title,
        workflow="AI_CREATE",
        kind="image",
        model=row.model or "",
        model_label=pinned.label if pinned else (row.model or ""),
        settings=AttemptSettings(
            resolution=(pinned.params.get("resolution", "default") if pinned else "default"),
            count=1,
            duration_s=None,
            audio=False,
        ),
        status=status,
        estimated=usd_from_micros(estimate),
        confirmed=confirmed,
        confirmed_from=confirmed_from,
        refunded=refunded,
        reconciled_at=reconciled,
        outcome=AttemptOutcome(row.outcome),
        requested_by=row.created_by,
    )


async def attempts(db: AsyncSession, ctx: TenantContext, flt: AttemptFilter) -> AttemptPage:
    """One page of paid generation attempts, newest first, with totals for the whole range.

    Raises:
        FieldValidationError: a bad cursor or range.
    """
    _check_range(flt)
    rows = _attempt_rows(ctx, flt)
    totals_row = (
        await db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(rows.c.estimate), 0),
                func.coalesce(
                    func.sum(rows.c.estimate).filter(
                        rows.c.status.in_(
                            (AttemptStatus.RESERVED.value, AttemptStatus.UNKNOWN.value)
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(func.coalesce(rows.c.actual, rows.c.estimate)).filter(
                        rows.c.status == AttemptStatus.CONFIRMED.value
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(rows.c.estimate).filter(rows.c.status == AttemptStatus.REFUNDED.value),
                    0,
                ),
                func.count().filter(
                    rows.c.status.in_((AttemptStatus.RESERVED.value, AttemptStatus.UNKNOWN.value))
                ),
            )
        )
    ).one()
    page = select(rows).order_by(rows.c.created_at.desc(), rows.c.id.desc())
    if flt.cursor:
        after_at, after_id = _decode_cursor(flt.cursor)
        page = page.where(
            or_(
                rows.c.created_at < after_at,
                and_(rows.c.created_at == after_at, rows.c.id < after_id),
            )
        )
    limit = max(1, min(flt.limit, PAGE_SIZE_MAX))
    found = (await db.execute(page.limit(limit + 1))).all()
    items = [_attempt(row) for row in found[:limit]]
    next_cursor = (
        _encode_cursor(found[limit - 1].created_at, found[limit - 1].id)
        if len(found) > limit
        else None
    )
    return AttemptPage(
        items=items,
        next_cursor=next_cursor,
        totals=AttemptTotals(
            attempts=totals_row[0],
            estimated=usd_from_micros(int(totals_row[1])),
            reserved=usd_from_micros(int(totals_row[2])),
            confirmed=usd_from_micros(int(totals_row[3])),
            refunded=usd_from_micros(int(totals_row[4])),
            unknown=totals_row[5],
        ),
    )


# ---- Prices


def prices(settings: Settings) -> PriceList:
    models = [m for m in settings.enabled_image_models if m in PINNED_MODELS]
    checked = max((PINNED_MODELS[m].price_checked_at for m in models), default=date(2026, 11, 18))
    return PriceList(
        as_of=datetime.combine(checked, time(), UTC),
        items=[
            Price(
                model=model,
                label=PINNED_MODELS[model].label,
                kind="image",
                resolution=PINNED_MODELS[model].params.get("resolution", "default"),
                unit_price=usd_from_micros(
                    usd_micros(PINNED_MODELS[model].estimated_usd_per_image)
                ),
                audio_unit_price=None,
                durations_s=None,
                price_is_fixed=PINNED_MODELS[model].price_is_fixed,
            )
            for model in models
        ],
    )
