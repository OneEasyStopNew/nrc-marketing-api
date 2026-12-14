"""Ad spend and results per campaign and ad, with freshness and pacing (NRC-54).

Every figure is an aggregate Meta reports for our own ad account. Money is a decimal string in
the ad account's currency (major units, e.g. "12.34" USD). Days are calendar days in the ad
account's time zone, as Meta reports them.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.ad_spend import (
    BudgetLevel,
    BudgetType,
    PacingState,
    SyncErrorCode,
    SyncOutcome,
    SyncTrigger,
)
from app.schemas.common import ApiModel, RequestModel

# The longest date range one request may cover.
MAX_WINDOW_DAYS: Final = 93
# The summary lists at most this many campaigns in alert; pacing_alert_count has them all.
MAX_PACING_ALERTS: Final = 50
# Meta's ids are numeric strings.
META_ID_PATTERN: Final = r"^[0-9]{1,64}$"

Money = Annotated[
    Decimal,
    Field(
        max_digits=18,
        decimal_places=2,
        description='Amount in the ad account currency, as a decimal string, e.g. "12.34".',
        examples=["12.34"],
    ),
]


class SpendWindowQuery(RequestModel):
    """Days in the ad account's time zone; to_date is inclusive."""

    from_date: date = Field(description="First day counted, e.g. 2026-12-01.")
    to_date: date = Field(description="Last day counted (inclusive).")

    @model_validator(mode="after")
    def _bounded_range(self) -> Self:
        if self.to_date < self.from_date:
            raise ValueError("to_date must not be before from_date")
        if self.to_date - self.from_date >= timedelta(days=MAX_WINDOW_DAYS):
            raise ValueError(f"the range may cover at most {MAX_WINDOW_DAYS} days")
        return self


class SpendPageQuery(SpendWindowQuery):
    cursor: str | None = Field(
        default=None, pattern=META_ID_PATTERN, description="next_cursor from the last page."
    )
    limit: int = Field(default=50, ge=1, le=100)


class FreshnessStatus(StrEnum):
    # Synced within AD_SPEND_STALE_AFTER_SECONDS.
    FRESH = "FRESH"
    # The last successful sync is older than that (whatever happened since: see last_outcome).
    STALE = "STALE"
    NEVER_SYNCED = "NEVER_SYNCED"


class AdSpendFreshness(ApiModel):
    """How current the figures are. Field names follow NRC-45's source freshness."""

    source: Literal["meta_ads_insights"] = "meta_ads_insights"
    status: FreshnessStatus
    as_of: datetime = Field(description="When this response was read.")
    last_synced_at: datetime | None = Field(
        description="Last successful sync from Meta; the figures are Meta's as of then."
    )
    last_attempt_at: datetime | None
    last_outcome: SyncOutcome | None
    last_trigger: SyncTrigger | None
    last_error_code: SyncErrorCode | None = Field(
        description="Why the last attempt failed; null after a success. The figures shown are "
        "the last good ones."
    )
    last_error_message: str | None
    next_sync_after: datetime | None = Field(
        description="The scheduled sync reads this ad account again from then on."
    )
    stale_after_seconds: int
    synced_from_date: date | None = Field(description="First day the stored figures cover.")
    synced_to_date: date | None = Field(description="Last day the stored figures cover.")
    covers_window: bool = Field(description="Every day of the window has been synced.")
    complete: bool = Field(
        description="True only when the window is covered and ended more than the lookback "
        "period before the last sync, so Meta will not revise these figures again."
    )
    sync_paused_reason: str | None = Field(
        description="Set when nothing is being synced now (sync off, or ad account unusable)."
    )


class SpendWindow(ApiModel):
    from_date: date
    to_date: date
    time_zone: str = Field(description="The ad account's IANA time zone; days are in it.")


class SpendMetrics(ApiModel):
    spend: Money
    impressions: int
    clicks: int
    results: int | None = Field(
        description="Meta's results for the objective; null when Meta reported none."
    )
    cost_per_result: Money | None = Field(description="spend / results; null without results.")


class SpendDay(ApiModel):
    date: date
    synced: bool = Field(description="False for days not synced yet: metrics are then null.")
    metrics: SpendMetrics | None


class ReportStatus(StrEnum):
    """Whether recruitment totals were recorded for these campaign codes and days."""

    REPORTED = "REPORTED"
    # Nothing recorded yet: show "not reported yet", never a zero.
    NOT_REPORTED = "NOT_REPORTED"


class RecruitmentFigures(ApiModel):
    """Leads, screened and enrolled from the recorded stage-group totals, and cost per enrolled.

    Written by NRC Connect's recruitment module (or, until it reports, an admin's import).
    """

    status: ReportStatus = Field(
        description="NOT_REPORTED: nothing recorded for these campaign codes and days yet; the "
        "counts and cost are then null (show 'not reported yet', never 0)."
    )
    leads: int | None
    screened: int | None
    enrolled: int | None
    spend: Money | None = Field(
        description="The spend cost_per_enrolled is worked out from (the same days); null "
        "before Meta's figures are synced."
    )
    cost_per_enrolled: Money | None = Field(
        description="spend / enrolled; null when not reported, no spend synced or 0 enrolled."
    )
    days_reported: int = Field(
        description="Distinct dates with recorded totals across the campaign codes (a date two "
        "codes share counts once); 0 when NOT_REPORTED."
    )
    first_day: date | None
    last_day: date | None
    last_recorded_at: datetime | None = Field(description="When the latest totals were recorded.")


class PendingFigure(ApiModel):
    """A figure the API can't give yet. Show the message, never a zero.

    None are pending since NRC-54's recruitment results: pending is an empty list, kept
    so a figure that depends on something not built yet can be listed again.
    """

    figure: Literal["cost_per_enrolled", "screened_per_campaign", "enrolled_per_campaign"]
    status: Literal["unavailable"] = "unavailable"
    reason: Literal["DEPENDENCY_NOT_BUILT"] = "DEPENDENCY_NOT_BUILT"
    message: str
    depends_on: list[str]


class BudgetRead(ApiModel):
    type: BudgetType
    level: BudgetLevel = Field(
        description="CAMPAIGN (campaign budget) or AD_SET (sum of the ad sets' budgets: every "
        "ad set for lifetime budgets, the ones running or spending today for daily budgets)."
    )
    amount: Money | None
    start_time: datetime | None
    stop_time: datetime | None


class PacingRead(ApiModel):
    state: PacingState
    alert: bool = Field(description="True for AHEAD and OVER_BUDGET.")
    ratio: Decimal | None = Field(
        description="actual_spend / expected_spend, e.g. 1.35 is 35% ahead; null without a "
        "budget or while not running."
    )
    expected_spend: Money | None = Field(description="The budget prorated to evaluated_at.")
    actual_spend: Money | None = Field(
        description="Today's spend (daily budget) or spend since start (lifetime budget)."
    )
    tolerance_pct: int
    evaluated_at: datetime


class AdCampaignRead(ApiModel):
    meta_campaign_id: str = Field(description="Meta's campaign id; NRC-52 campaigns link by it.")
    name: str
    objective: str | None
    configured_status: str = Field(description="Meta's status: ACTIVE, PAUSED, ...")
    effective_status: str = Field(description="Meta's effective_status, e.g. ACTIVE, PAUSED.")
    currency: str
    budget: BudgetRead
    lifetime_spend: Money
    pacing: PacingRead
    metrics: SpendMetrics = Field(description="Totals of the window's synced days.")
    recruitment: RecruitmentFigures = Field(
        description="Recorded recruitment totals for the campaign codes of the ad runs on this "
        "campaign, same days; cost_per_enrolled is metrics.spend / enrolled."
    )
    last_seen_at: datetime = Field(description="When Meta last listed this campaign.")


class AdCampaignPage(ApiModel):
    window: SpendWindow
    freshness: AdSpendFreshness
    items: list[AdCampaignRead]
    next_cursor: str | None


class AdRead(ApiModel):
    meta_ad_id: str
    meta_campaign_id: str
    meta_adset_id: str | None
    name: str
    configured_status: str
    effective_status: str
    metrics: SpendMetrics
    recruitment: RecruitmentFigures = Field(
        description="Recorded recruitment totals for the campaign code of the ad run of this ad."
    )
    last_seen_at: datetime


class AdPage(ApiModel):
    window: SpendWindow
    freshness: AdSpendFreshness
    items: list[AdRead]
    next_cursor: str | None


class PacingAlertRead(ApiModel):
    meta_campaign_id: str
    name: str
    pacing: PacingRead


class AdSpendSummaryRead(ApiModel):
    social_set_id: UUID
    ad_account_id: str
    currency: str
    window: SpendWindow
    freshness: AdSpendFreshness
    totals: SpendMetrics
    daily: list[SpendDay] = Field(description="Every day of the window, oldest first.")
    campaigns: int = Field(
        description="Campaigns Meta listed for the ad account at the last successful sync."
    )
    pacing_alert_count: int = Field(description="Campaigns AHEAD or OVER_BUDGET now.")
    pacing_alerts: list[PacingAlertRead] = Field(
        max_length=MAX_PACING_ALERTS,
        description=f"Campaigns AHEAD or OVER_BUDGET, by Meta campaign id, at most "
        f"{MAX_PACING_ALERTS}; pacing_alert_count has the total.",
    )
    recruitment: RecruitmentFigures = Field(
        description="Recorded recruitment totals for the campaign codes of every ad run on this ad "
        "account, same days; spend and cost_per_enrolled count those runs' campaigns only."
    )
    pending: list[PendingFigure] = Field(
        description="Figures the API can't give yet; empty since recruitment results are "
        "recorded (NRC-54)."
    )


class AdSpendSyncRequestRead(ApiModel):
    """A sync asked for: the scheduled job reads Meta on its next run (202 Accepted)."""

    requested_at: datetime
    freshness: AdSpendFreshness = Field(
        description="The figures as they are now; poll GET .../ad-spend until last_synced_at "
        "(or last_attempt_at, after a failure) is later than requested_at."
    )
