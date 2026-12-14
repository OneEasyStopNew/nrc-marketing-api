"""Balance forecasts (NRC-43): how many images a plan can afford, and whether the whole plan fits.

Read-only: nothing is stored or reserved, and the provider is never called (its /estimate stays in
the worker). Each generation is priced and reserved again when it is submitted, under the
tenant's admission lock, so a forecast is advice, never a promise.

What can be spent is the balance's available_to_spend (GET /usage/balance), capped by what remains
of the monthly allocation. Prices per attempt:
- a fixed-price model: the latest price the provider's usage report confirmed for this
  organisation within USAGE_PRICE_MAX_AGE_DAYS (USAGE_FLAT), else the pinned estimate (PINNED);
- a token-priced model (Marketing Studio): a range from the average confirmed single-image cost
  (USAGE_SINGLE), else the pinned estimate, up to the per-image cap a quote of it can reach
  (allocations.worst_case_usd_micros).
Every planned image counts 1 + USAGE_REGENERATION_ALLOWANCE attempts.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import FieldValidationError
from app.models import Job
from app.models.enums import (
    ActualCostSource,
    ForecastFit,
    ForecastPriceSource,
    ForecastStatus,
    ForecastUnavailableReason,
)
from app.schemas.usage import Forecast, ForecastItem, ForecastItemRequest, ForecastRequest
from app.services import allocations, usage
from app.services.analytics.common import usd_from_micros
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.spend import usd_micros


@dataclass(frozen=True, slots=True)
class UnitPrice:
    # Micro-USD per attempt: expected and highest, and where the expected one comes from.
    expected: int
    highest: int
    source: ForecastPriceSource
    as_of: datetime


@dataclass(frozen=True, slots=True)
class _Confirmed:
    micros: int
    as_of: datetime


async def _confirmed_prices(
    db: AsyncSession, tenant_id: UUID, provider: str, models: list[str], since: datetime
) -> tuple[dict[str, _Confirmed], dict[str, _Confirmed]]:
    """This tenant's provider-confirmed prices since `since`, by model: the latest flat price and
    the average single-image cost. Two queries for the whole plan, never one per line."""
    base = (
        Job.tenant_id == tenant_id,
        Job.provider == provider,
        Job.model.in_(models),
        Job.provider_cost_confirmed_at >= since,
        # A zero or missing cost is never a price: it would divide by zero or promise everything.
        Job.provider_cost_actual_usd_micros > 0,
    )
    flat_rows = (
        await db.execute(
            select(Job.model, Job.provider_cost_actual_usd_micros, Job.provider_cost_confirmed_at)
            .where(*base, Job.provider_cost_actual_source == ActualCostSource.USAGE_FLAT)
            .ext(distinct_on(Job.model))
            .order_by(Job.model, Job.provider_cost_confirmed_at.desc(), Job.id.desc())
        )
    ).all()
    single_rows = (
        await db.execute(
            select(
                Job.model,
                func.avg(Job.provider_cost_actual_usd_micros),
                func.max(Job.provider_cost_confirmed_at),
            )
            .where(*base, Job.provider_cost_actual_source == ActualCostSource.USAGE_SINGLE)
            .group_by(Job.model)
        )
    ).all()
    # The filters above exclude NULLs; the checks narrow the column types for mypy.
    flat = {
        model: _Confirmed(micros, as_of)
        for model, micros, as_of in flat_rows
        if model is not None and micros is not None and as_of is not None
    }
    single = {
        # An average of whole micro-USD, rounded up like every other price.
        model: _Confirmed(int(Decimal(average).to_integral_value(ROUND_CEILING)), as_of)
        for model, average, as_of in single_rows
        if model is not None and average is not None and as_of is not None
    }
    return flat, single


def unit_price(
    model: str, settings: Settings, flat: dict[str, _Confirmed], single: dict[str, _Confirmed]
) -> UnitPrice:
    pinned = PINNED_MODELS[model]
    highest = allocations.worst_case_usd_micros(settings, model)
    confirmed = (flat if pinned.price_is_fixed else single).get(model)
    if confirmed is not None:
        expected, source, as_of = confirmed.micros, ForecastPriceSource.USAGE, confirmed.as_of
    else:
        expected = usd_micros(pinned.estimated_usd_per_image)
        source = ForecastPriceSource.PINNED
        as_of = datetime.combine(pinned.price_checked_at, time(), UTC)
    if pinned.price_is_fixed:
        # The provider's own price is the most it charges.
        highest = expected
    return UnitPrice(expected=min(expected, highest), highest=highest, source=source, as_of=as_of)


def plan_cost(count: int, unit: int, factor: Decimal) -> int:
    # Micro-USD for `count` usable images, each `factor` attempts; rounded up.
    return int((Decimal(count) * unit * factor).to_integral_value(ROUND_CEILING))


def affordable(spendable: int | None, unit: int, factor: Decimal) -> int | None:
    # Usable images `spendable` covers; None without a balance or with no price to divide by.
    per_image = unit * factor
    if spendable is None or per_image <= 0:
        return None
    return int((Decimal(spendable) / per_image).to_integral_value(ROUND_FLOOR))


def _item(
    line: ForecastItemRequest,
    enabled: frozenset[str],
    prices: dict[str, UnitPrice],
    spendable: int | None,
    factor: Decimal,
) -> tuple[ForecastItem, UnitPrice | None]:
    reason: ForecastUnavailableReason | None = None
    if line.kind == "video":
        reason = ForecastUnavailableReason.VIDEO_NOT_PRICED
    elif line.model not in enabled:
        reason = ForecastUnavailableReason.MODEL_NOT_ENABLED
    price = None if reason is not None else prices[line.model]
    if price is None:
        return (
            ForecastItem(
                kind=line.kind,
                model=line.model,
                count=line.count,
                status=ForecastStatus.UNAVAILABLE,
                reason=reason,
                unit_price=None,
                unit_price_max=None,
                price_source=None,
                price_as_of=None,
                cost=None,
                cost_max=None,
                affordable_min=None,
                affordable_max=None,
            ),
            None,
        )
    return (
        ForecastItem(
            kind=line.kind,
            model=line.model,
            count=line.count,
            status=ForecastStatus.AVAILABLE,
            reason=None,
            unit_price=usd_from_micros(price.expected),
            unit_price_max=usd_from_micros(price.highest),
            price_source=price.source,
            price_as_of=price.as_of,
            cost=usd_from_micros(plan_cost(line.count, price.expected, factor)),
            cost_max=usd_from_micros(plan_cost(line.count, price.highest, factor)),
            affordable_min=affordable(spendable, price.highest, factor),
            affordable_max=affordable(spendable, price.expected, factor),
        ),
        price,
    )


def fit(spendable: int, total: int, total_max: int) -> ForecastFit:
    if total_max <= spendable:
        return ForecastFit.FITS
    if total <= spendable:
        return ForecastFit.MAY_FIT
    return ForecastFit.DOES_NOT_FIT


async def _spendable(
    db: AsyncSession, ctx: TenantContext, settings: Settings, provider: str, now: datetime
) -> tuple[ForecastUnavailableReason | None, datetime | None, int | None, int | None]:
    # (reason it is unavailable, balance as_of, available to spend, allocation remaining).
    figures = await usage.balance_figures(db, ctx.tenant_id, provider)
    remaining = (await allocations.use(db, ctx.tenant_id, provider, now)).remaining
    snapshot = figures.snapshot
    if snapshot is None:
        return ForecastUnavailableReason.NO_BALANCE, None, None, remaining
    as_of = figures.as_of
    age = usage.snapshot_age_seconds(snapshot.as_of, now)
    if usage.is_stale(age, settings.usage_snapshot_max_age_hours):
        return ForecastUnavailableReason.STALE_BALANCE, as_of, None, remaining
    available = figures.available_to_spend(usd_micros(settings.usage_safety_reserve_usd))
    return None, as_of, available, remaining


async def forecast(
    db: AsyncSession,
    ctx: TenantContext,
    data: ForecastRequest,
    settings: Settings,
    now: datetime,
) -> Forecast:
    """Price a plan against what this organisation can spend. Read-only.

    Raises:
        FieldValidationError: more lines than USAGE_FORECAST_MAX_ITEMS.
    """
    limit = settings.usage_forecast_max_items
    if len(data.items) > limit:
        raise FieldValidationError("items", f"At most {limit} items.", "too_long")
    provider = usage.provider_name(settings)
    enabled = frozenset(m for m in settings.enabled_image_models if m in PINNED_MODELS)
    models = sorted({line.model for line in data.items if line.kind == "image"} & enabled)
    since = now - timedelta(days=settings.usage_price_max_age_days)
    flat, single = await _confirmed_prices(db, ctx.tenant_id, provider, models, since)
    prices = {model: unit_price(model, settings, flat, single) for model in models}
    reason, balance_as_of, available, remaining = await _spendable(db, ctx, settings, provider, now)
    spendable = available if remaining is None or available is None else min(available, remaining)
    factor = 1 + settings.usage_regeneration_allowance
    lines = [_item(line, enabled, prices, spendable, factor) for line in data.items]
    priced = [(line, price) for line, price in lines if price is not None]
    unpriced = next((item.reason for item, price in lines if price is None), None)
    total = sum(plan_cost(line.count, price.expected, factor) for line, price in priced)
    total_max = sum(plan_cost(line.count, price.highest, factor) for line, price in priced)
    reason = reason or unpriced
    return Forecast(
        provider=provider,
        status=ForecastStatus.AVAILABLE if reason is None else ForecastStatus.UNAVAILABLE,
        reason=reason,
        as_of=now,
        balance_as_of=balance_as_of,
        available_to_spend=None if available is None else usd_from_micros(available),
        allocation_remaining=None if remaining is None else usd_from_micros(remaining),
        spendable=None if spendable is None else usd_from_micros(spendable),
        regeneration_allowance=settings.usage_regeneration_allowance,
        items=[item for item, _ in lines],
        total_cost=None if unpriced else usd_from_micros(total),
        total_cost_max=None if unpriced else usd_from_micros(total_max),
        fit=None if reason is not None or spendable is None else fit(spendable, total, total_max),
    )
