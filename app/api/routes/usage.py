# Usage page (NRC-42, NRC-43, NRC-62): generation balance, paid attempts, alerts, forecasts and
# prices. Forecasts are read-only but show the balance, so they need spend:read too.
# Balance, attempts and alerts are cost, so they need spend:read (admin); recording a figure needs
# membership:manage (admin); prices are the same estimates the model picker shows any creator.

from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import CreativeReader, DbSession, RequestTime, SettingsDep, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.common import ErrorBody
from app.schemas.usage import (
    AttemptPage,
    Balance,
    BalanceEntryCreate,
    BalanceEntryList,
    BalanceEntryRead,
    BillingAlertList,
    Forecast,
    ForecastRequest,
    PriceList,
    TenantAllocationRead,
    TenantAllocationSet,
)
from app.services import allocations, billing_alerts, forecasts, usage


async def _no_store(response: Response) -> None:
    # Money figures of one tenant: never cached by browsers, CDNs or shared proxies.
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/usage", tags=["usage"], dependencies=[Depends(_no_store)])

SpendReader = Annotated[TenantContext, Depends(require_capability(Capability.SPEND_READ))]
BalanceRecorder = Annotated[
    TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))
]
_422: dict[int | str, dict[str, object]] = {
    422: {"model": ErrorBody, "description": "Invalid filters or body (VALIDATION_FAILED)."}
}


@router.get(
    "/balance",
    summary="Generation balance: last console figure less what was billed since, and reserved",
    description="The image provider has no balance API and is topped up only in its own console "
    "(recharge_url). An administrator records the console figure (POST /usage/balance-entries); "
    "the amount is that figure plus recorded top-ups less every generation billed since "
    "(basis LEDGER). UNAVAILABLE until a figure is recorded. available_to_spend is amount "
    "less reserved and safety_reserve; stale is true when the console figure is older than the "
    "configured age. billed_since_snapshot is split into confirmed (provider-reported), "
    "estimated and at_reserve (counted at the configured reserve because the provider quoted no "
    "dollar price: an upper bound, not the charge).",
)
async def get_balance(
    ctx: SpendReader, db: DbSession, settings: SettingsDep, now: RequestTime
) -> Balance:
    return await usage.balance(db, ctx, settings, now)


@router.get(
    "/balance-entries",
    summary="Recorded console figures and top-ups, newest first (last 50)",
)
async def list_balance_entries(
    ctx: SpendReader, db: DbSession, settings: SettingsDep
) -> BalanceEntryList:
    return await usage.list_entries(db, ctx, settings)


@router.post(
    "/balance-entries",
    status_code=status.HTTP_201_CREATED,
    summary="Record the balance the provider console shows, or funds added there",
    description="Insert-only and audited (who, when). A SNAPSHOT replaces earlier figures; a "
    "TOP_UP adds to the latest snapshot. Nothing is charged or sent to the provider.",
    responses=_422,
)
async def record_balance_entry(
    data: BalanceEntryCreate,
    ctx: BalanceRecorder,
    db: DbSession,
    settings: SettingsDep,
    now: RequestTime,
) -> BalanceEntryRead:
    return await usage.record_entry(db, ctx, data, settings, now)


@router.get(
    "/attempts",
    summary="Paid generation attempts with estimate, bill and refund, newest first",
    description="One row per generation job that was priced and reserved, in your studies. "
    "totals cover the whole filtered range. Dates are UTC days, both included.",
    responses=_422,
)
async def list_attempts(
    ctx: SpendReader,
    db: DbSession,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    model: Annotated[str | None, Query(max_length=100)] = None,
    creative_id: UUID | None = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=usage.PAGE_SIZE_MAX)] = 50,
) -> AttemptPage:
    flt = usage.AttemptFilter(
        from_date=from_date,
        to_date=to_date,
        model=model,
        creative_id=creative_id,
        cursor=cursor,
        limit=limit,
    )
    return await usage.attempts(db, ctx, flt)


@router.get(
    "/alerts",
    summary="Billing alerts: low balance, stale figure, recharge needed, unconfirmed usage",
    description="Opened and cleared by the hourly usage reconciliation; at most one open per "
    "kind. Open alerts first, then the most recently cleared (last 50). Read-only.",
)
async def list_billing_alerts(
    ctx: SpendReader, db: DbSession, settings: SettingsDep
) -> BillingAlertList:
    return await billing_alerts.list_alerts(db, ctx, settings)


@router.get(
    "/allocation",
    summary="This organisation's monthly cap on image generation spend, and its use",
    description="Separate from the provider balance. No cap (amount null) until an "
    "administrator sets one. While one is set, POST /creative-jobs answers 429 with "
    "details.reason ALLOCATION_EXHAUSTED when the model's highest price is more than what "
    "remains after the generations already admitted and not priced yet, and a job the worker "
    "prices above what remains fails ALLOCATION_EXHAUSTED, unbilled.",
)
async def get_allocation(
    ctx: SpendReader, db: DbSession, settings: SettingsDep, now: RequestTime
) -> TenantAllocationRead:
    return await allocations.read(db, ctx, usage.provider_name(settings), now)


@router.put(
    "/allocation",
    summary="Set or remove this organisation's monthly cap on image generation spend",
    description="Insert-only and audited (who, when): the latest setting is in force. null "
    "removes the cap. Applies to generations created this month, including ones already "
    "billed.",
    responses=_422,
)
async def set_allocation(
    data: TenantAllocationSet,
    ctx: BalanceRecorder,
    db: DbSession,
    settings: SettingsDep,
    now: RequestTime,
) -> TenantAllocationRead:
    return await allocations.set_allocation(db, ctx, data, usage.provider_name(settings), now)


@router.post(
    "/forecasts",
    summary="How many images a plan can afford, and whether the whole plan fits",
    description="Read-only: nothing is stored or reserved (no Idempotency-Key). Checks the plan "
    "against available_to_spend of GET /usage/balance, capped by the monthly allocation. "
    "Prices per attempt come from this organisation's provider-confirmed generations "
    "(price_source USAGE), else the checked estimates (PINNED); token-priced models get a range "
    "up to the reserve. status UNAVAILABLE with reason NO_BALANCE or STALE_BALANCE when no "
    "current console figure is recorded, VIDEO_NOT_PRICED for a video line, MODEL_NOT_ENABLED "
    "for a model that isn't enabled. 422 above USAGE_FORECAST_MAX_ITEMS lines.",
    responses=_422,
)
async def forecast_usage(
    data: ForecastRequest,
    ctx: SpendReader,
    db: DbSession,
    settings: SettingsDep,
    now: RequestTime,
) -> Forecast:
    return await forecasts.forecast(db, ctx, data, settings, now)


@router.get(
    "/prices",
    summary="Price per image of each enabled model (provider estimates)",
    description="The approved models' checked estimates, the same as GET /generation-models. "
    "Token-priced models (price_is_fixed false) vary per request; each job is priced exactly "
    "before it is sent.",
)
async def list_prices(ctx: CreativeReader, settings: SettingsDep) -> PriceList:
    return usage.prices(settings)
