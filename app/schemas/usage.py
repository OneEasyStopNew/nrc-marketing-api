# Generation usage, balance and prices (NRC-42, NRC-62): the web's Usage page.
#
# Shapes follow the contract proposed in the web app (src/api/usage.ts) so the page reads them
# unchanged. Money is a USD decimal string with six places, never a float; estimated, reserved,
# confirmed and refunded amounts stay separate and are never added together.

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.models.enums import (
    AllocationPeriod,
    BillingAlertKind,
    ForecastFit,
    ForecastPriceSource,
    ForecastStatus,
    ForecastUnavailableReason,
)
from app.models.usage import NOTE_MAX_CHARS, BalanceEntryKind
from app.schemas.analytics import UsdAmount
from app.schemas.common import ApiModel, RequestModel


class BalanceSource(StrEnum):
    # LIVE: current as far as the module can know: the last console figure an administrator
    # recorded, plus recorded top-ups, less every generation the module billed since.
    LIVE = "LIVE"
    # SNAPSHOT: a figure from the provider without the spending since (not produced today; kept so
    # the web's enum stays the same).
    SNAPSHOT = "SNAPSHOT"
    # UNAVAILABLE: nothing recorded yet.
    UNAVAILABLE = "UNAVAILABLE"


class BalanceBasis(StrEnum):
    # How a LIVE amount was worked out. The provider reports no balance through its API, so the
    # module keeps it from the console figure and its own records.
    LEDGER = "LEDGER"


class BalanceAllocation(ApiModel):
    allocated: UsdAmount
    confirmed_used: UsdAmount
    reserved: UsdAmount
    remaining: UsdAmount


class BalanceSnapshotRead(ApiModel):
    amount: UsdAmount = Field(description="The figure the provider console showed.")
    as_of: datetime = Field(description="When the console showed it.")
    recorded_by: str


class Balance(ApiModel):
    provider: str
    currency: Literal["USD"] = "USD"
    source: BalanceSource
    amount: UsdAmount | None = Field(
        description="Balance now; null when nothing is recorded. Never below zero: the provider "
        "refuses requests at zero."
    )
    as_of: datetime | None = Field(
        description="Time of the latest figure the amount includes: the console figure, a top-up "
        "or a billed generation."
    )
    reserved: UsdAmount = Field(
        description="Held for this organisation's generations that are running and not billed yet."
    )
    allocation: BalanceAllocation | None = Field(
        default=None,
        description="This organisation's monthly allocation (GET /usage/allocation), separate "
        "from the provider balance; null when no cap is set. confirmed_used is what was billed "
        "this month (provider-confirmed, else estimated).",
    )
    low_threshold: UsdAmount
    recharge_url: str | None = Field(
        description="The provider console's billing page. Funds are never added from the module."
    )
    provider_tokens: int | None = Field(
        default=None, description="Only when the provider reports tokens itself; it does not."
    )
    basis: BalanceBasis | None = Field(
        description="LEDGER: worked out from the recorded console figure and the module's own "
        "records, because the provider has no balance API. Null when unavailable."
    )
    snapshot: BalanceSnapshotRead | None = Field(
        description="The latest console figure the amount starts from."
    )
    billed_since_snapshot: UsdAmount = Field(
        description="Generations billed since that figure (provider-reported cost, else estimate)."
    )
    top_ups_since_snapshot: UsdAmount
    billed_confirmed_since_snapshot: UsdAmount = Field(
        description="Part of billed_since_snapshot the provider reported itself: confirmed from "
        "its hourly usage report when that hour's count matched exactly."
    )
    billed_estimated_since_snapshot: UsdAmount = Field(
        description="Part of billed_since_snapshot counted at the job's estimate (the provider "
        "reports no cost per request): the quote when it gave one, or a job priced before the "
        "estimate's basis was recorded."
    )
    billed_at_reserve_since_snapshot: UsdAmount = Field(
        description="Part of billed_since_snapshot counted at the configured reserve because the "
        "provider quoted no dollar price (Marketing Studio). An upper bound, not the charge."
    )
    snapshot_age_seconds: int | None = Field(
        description="Seconds since the console figure was taken; null when none."
    )
    stale: bool | None = Field(
        description="True when the console figure is older than USAGE_SNAPSHOT_MAX_AGE_HOURS: "
        "the amount may be out of date. Null when nothing is recorded.",
    )
    reconciled_at: datetime | None = Field(
        default=None,
        description="When the hourly usage reconciliation last worked out this balance; null "
        "before its first run (or with nothing recorded).",
    )
    unconfirmed_since_snapshot: int = Field(
        default=0,
        description="Billed generations since the console figure whose cost the provider has "
        "not confirmed yet (counted at their estimate or the reserve).",
    )
    safety_reserve: UsdAmount = Field(description="Kept back from available_to_spend (a setting).")
    available_to_spend: UsdAmount | None = Field(
        description="amount - reserved - safety_reserve, never below zero: what new generations "
        "may use. Null when nothing is recorded. Only right when one organisation uses the "
        "provider account (production): organisations sharing an account (staging) each count "
        "only their own spending, so each sees more than is left."
    )


class BalanceEntryCreate(RequestModel):
    kind: BalanceEntryKind = Field(
        description="SNAPSHOT: the balance the provider console shows now (replaces earlier "
        "figures). TOP_UP: funds added after the latest snapshot."
    )
    amount: Decimal = Field(ge=0, le=Decimal(1_000_000), max_digits=13, decimal_places=6)
    as_of: AwareDatetime | None = Field(
        default=None, description="When the console showed it; now when omitted. Not in the future."
    )
    note: str | None = Field(default=None, max_length=NOTE_MAX_CHARS)


class BalanceEntryRead(ApiModel):
    id: UUID
    provider: str
    kind: BalanceEntryKind
    amount: UsdAmount
    as_of: datetime
    note: str | None
    recorded_by: str
    created_at: datetime


class BalanceEntryList(ApiModel):
    items: list[BalanceEntryRead]


class AttemptStatus(StrEnum):
    RESERVED = "RESERVED"
    CONFIRMED = "CONFIRMED"
    REFUNDED = "REFUNDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class AttemptOutcome(StrEnum):
    USED = "USED"
    REJECTED_BY_VALIDATION = "REJECTED_BY_VALIDATION"
    REPLACED = "REPLACED"
    DISCARDED = "DISCARDED"
    NO_OUTPUT = "NO_OUTPUT"


class ConfirmedFrom(StrEnum):
    # The provider reported the cost: its hourly usage report, when the hour's count matched ours
    # exactly (NRC-42), or its status response.
    PROVIDER = "PROVIDER"
    # The provider's exact estimate for this request; Higgsfield documents the estimate for the
    # account as the amount a successful request is charged.
    ESTIMATE = "ESTIMATE"


class AttemptSettings(ApiModel):
    resolution: str
    count: int
    duration_s: int | None
    audio: bool


class Attempt(ApiModel):
    attempt_id: UUID
    created_at: datetime
    creative_id: UUID
    creative_version: int
    study_title: str
    workflow: Literal["AI_CREATE", "VALIDATION_ONLY"]
    kind: Literal["image", "video"]
    model: str
    model_label: str
    settings: AttemptSettings
    status: AttemptStatus
    estimated: UsdAmount
    confirmed: UsdAmount | None
    confirmed_from: ConfirmedFrom | None
    refunded: UsdAmount | None
    reconciled_at: datetime | None
    outcome: AttemptOutcome
    requested_by: str


class AttemptTotals(ApiModel):
    attempts: int
    estimated: UsdAmount
    reserved: UsdAmount
    confirmed: UsdAmount
    refunded: UsdAmount
    unknown: int = Field(description="Attempts whose billed amount is not known yet.")


class AttemptPage(ApiModel):
    items: list[Attempt]
    next_cursor: str | None
    totals: AttemptTotals = Field(description="For the whole filtered range, not only this page.")


class Price(ApiModel):
    model: str
    label: str
    kind: Literal["image", "video"]
    resolution: str
    unit_price: UsdAmount = Field(description="Per image, or per second of video.")
    audio_unit_price: UsdAmount | None
    durations_s: list[int] | None
    price_is_fixed: bool = Field(
        description="False: token-priced, so each request's exact price comes from its estimate."
    )


class PriceList(ApiModel):
    currency: Literal["USD"] = "USD"
    as_of: datetime = Field(description="When the prices were last checked with the provider.")
    items: list[Price]


class BillingAlertRead(ApiModel):
    id: UUID
    kind: BillingAlertKind = Field(
        description="LOW_BALANCE: what is left after running generations is at or below "
        "low_threshold. STALE_SNAPSHOT: the latest console figure is older than "
        "USAGE_SNAPSHOT_MAX_AGE_HOURS; record a new one. RECHARGE_NEEDED: the provider refused a "
        "generation for lack of funds since the latest figure or top-up; add funds in its "
        "console, then record the top-up. UNCONFIRMED_USAGE: billed generations of a fixed-price "
        "model the provider's usage report has not confirmed after "
        "USAGE_UNCONFIRMED_ALERT_HOURS; they stay counted at their estimate. Token-priced models "
        "often stay estimated and never raise it."
    )
    opened_at: datetime
    cleared_at: datetime | None = Field(description="Null while the alert is open.")
    amount: UsdAmount | None = Field(
        description="LOW_BALANCE only: what was left when the alert opened."
    )
    count: int | None = Field(
        description="UNCONFIRMED_USAGE only: generations unconfirmed when the alert opened."
    )


class TenantAllocationSet(RequestModel):
    amount: Decimal | None = Field(
        ge=0,
        le=Decimal(1_000_000),
        max_digits=13,
        decimal_places=6,
        description="This organisation's monthly cap on image generation spend, in USD; null "
        "removes the cap. Required (send null explicitly).",
    )


class TenantAllocationRead(ApiModel):
    amount: UsdAmount | None = Field(description="The monthly cap; null when none is set.")
    period: AllocationPeriod = Field(
        description="MONTH: generations created in the current calendar month (UTC)."
    )
    period_start: datetime
    billed: UsdAmount = Field(
        description="Billed this month: the provider-confirmed cost, else the estimate."
    )
    reserved: UsdAmount = Field(description="Held for generations still running.")
    remaining: UsdAmount | None = Field(
        description="amount - billed - reserved, never below zero; null with no cap. A new "
        "generation is refused (429 ALLOCATION_EXHAUSTED) when the model's highest price is "
        "more than this."
    )
    set_by: str | None
    set_at: datetime | None


# The most images one forecast line may plan.
FORECAST_MAX_COUNT: Final = 100_000
# Model ids are letters, digits and . _ / : - (e.g. higgsfield-ai/soul/v2/standard).
MODEL_ID_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,99}$"


class ForecastItemRequest(RequestModel):
    kind: Literal["image", "video"] = "image"
    model: str = Field(min_length=1, max_length=100, pattern=MODEL_ID_PATTERN)
    count: int = Field(ge=1, le=FORECAST_MAX_COUNT, description="Usable images planned.")


class ForecastRequest(RequestModel):
    items: list[ForecastItemRequest] = Field(
        min_length=1,
        max_length=100,
        description="The plan, one line per model. At most USAGE_FORECAST_MAX_ITEMS lines (422 "
        "above it).",
    )


class ForecastItem(ApiModel):
    kind: Literal["image", "video"]
    model: str
    count: int
    status: ForecastStatus
    reason: ForecastUnavailableReason | None = Field(
        description="Why this line has no price: VIDEO_NOT_PRICED or MODEL_NOT_ENABLED."
    )
    unit_price: UsdAmount | None = Field(
        description="Expected price per attempt: the latest provider-confirmed price of a "
        "fixed-price model, the average confirmed price of a token-priced one, else the pinned "
        "estimate."
    )
    unit_price_max: UsdAmount | None = Field(
        description="Highest price per attempt: unit_price for a fixed-price model, the "
        "per-image cost cap (GENERATION_MAX_COST_USD_PER_IMAGE) for a token-priced one, whose "
        "quote can be anything up to it."
    )
    price_source: ForecastPriceSource | None = Field(
        description="Where unit_price comes from: USAGE (provider-confirmed generations of this "
        "organisation, within USAGE_PRICE_MAX_AGE_DAYS) or PINNED (the checked estimate)."
    )
    price_as_of: datetime | None = Field(description="When unit_price was confirmed or checked.")
    cost: UsdAmount | None = Field(
        description="count at unit_price, with the regeneration allowance."
    )
    cost_max: UsdAmount | None = Field(
        description="count at unit_price_max, with the regeneration allowance."
    )
    affordable_min: int | None = Field(
        description="Usable images of this model alone that what can be spent covers at "
        "unit_price_max; null without a balance."
    )
    affordable_max: int | None = Field(
        description="The same at unit_price; null without a balance."
    )


class Forecast(ApiModel):
    provider: str
    currency: Literal["USD"] = "USD"
    status: ForecastStatus = Field(
        description="UNAVAILABLE when there is no current balance or a line has no price; the "
        "lines that have one are still priced."
    )
    reason: ForecastUnavailableReason | None = Field(
        description="NO_BALANCE, STALE_BALANCE, or the first unpriced line's reason."
    )
    as_of: datetime = Field(description="When the forecast was made. Nothing is stored.")
    balance_as_of: datetime | None = Field(description="as_of of GET /usage/balance.")
    available_to_spend: UsdAmount | None = Field(
        description="available_to_spend of GET /usage/balance; null when unavailable or stale."
    )
    allocation_remaining: UsdAmount | None = Field(
        description="What remains of the monthly allocation; null with no cap."
    )
    spendable: UsdAmount | None = Field(
        description="The lower of available_to_spend and allocation_remaining."
    )
    regeneration_allowance: Decimal = Field(
        description="Extra attempts counted per usable image (0.5: one regeneration in two)."
    )
    items: list[ForecastItem]
    total_cost: UsdAmount | None = Field(description="Sum of cost; null if a line is unpriced.")
    total_cost_max: UsdAmount | None = Field(
        description="Sum of cost_max; null if a line is unpriced."
    )
    fit: ForecastFit | None = Field(
        description="FITS: total_cost_max is within spendable. MAY_FIT: only total_cost is. "
        "DOES_NOT_FIT: total_cost is more. Null when status is UNAVAILABLE. Not a reservation: "
        "each generation is priced and reserved again when it is submitted."
    )


class BillingAlertList(ApiModel):
    items: list[BillingAlertRead] = Field(
        description="Open alerts first, then the most recently cleared; at most 50."
    )
