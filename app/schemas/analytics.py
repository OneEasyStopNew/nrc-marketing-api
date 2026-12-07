"""Analytics contract (NRC-45): generation, validation and social-post dashboards (NRC-46).

Every figure is either real data or an explicit `Unavailable` with a reason. A figure the API
cannot produce yet is never sent as zero. Each response also says how fresh each source is.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.enums import ExecutionState, ValidationInputKind
from app.schemas.common import ApiModel, RequestModel

# The longest date range one request may aggregate (bounded queries).
MAX_WINDOW_DAYS: Final = 366
# IANA names are letters, digits and _ + - /; the database decides whether the zone exists.
TIME_ZONE_PATTERN: Final = r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$"
# Money on the wire: a USD amount with exactly six decimal places (micro-USD precision), sent as
# a JSON string such as "0.094000" so no client parses it as a float. Up to 99,999,999.999999.
UsdAmount = Annotated[
    Decimal,
    Field(
        max_digits=14,
        decimal_places=6,
        description='USD as a decimal string with six places, e.g. "0.094000".',
        examples=["0.094000"],
    ),
]


class AnalyticsQuery(RequestModel):
    """Shared filters. Dates are calendar days in time_zone; to_date is inclusive."""

    from_date: date = Field(description="First local day counted, e.g. 2026-11-01.")
    to_date: date = Field(description="Last local day counted (inclusive).")
    time_zone: str = Field(
        pattern=TIME_ZONE_PATTERN,
        description="IANA time zone the days are in, e.g. Asia/Kolkata, America/New_York or UTC. "
        "Required: the API never guesses the viewer's zone.",
        examples=["Asia/Kolkata"],
    )
    study_id: UUID | None = Field(
        default=None, description="Only this study. Without it, every study you can access."
    )

    @model_validator(mode="after")
    def _bounded_range(self) -> Self:
        if self.to_date < self.from_date:
            raise ValueError("to_date must not be before from_date")
        if self.to_date - self.from_date >= timedelta(days=MAX_WINDOW_DAYS):
            raise ValueError(f"the range may cover at most {MAX_WINDOW_DAYS} days")
        return self


class UnavailableReason(StrEnum):
    # The feature that produces this data is not built yet; depends_on lists the tickets.
    DEPENDENCY_NOT_BUILT = "DEPENDENCY_NOT_BUILT"
    # Your role may not see this figure (e.g. provider spend needs spend:read).
    NOT_PERMITTED = "NOT_PERMITTED"
    # Needs a connected account plus provider app review or access that is not granted yet.
    PROVIDER_ACCESS_PENDING = "PROVIDER_ACCESS_PENDING"


class Unavailable(ApiModel):
    """A figure the API cannot give. Show the message; never render it as zero."""

    status: Literal["unavailable"] = "unavailable"
    reason: UnavailableReason
    message: str
    depends_on: list[str] = Field(description="Jira keys that make this figure available.")


class AnalyticsWindow(ApiModel):
    from_date: date
    to_date: date
    time_zone: str
    start_at: datetime = Field(description="from_date 00:00 in time_zone, as UTC (inclusive).")
    end_at: datetime = Field(description="The day after to_date, 00:00 in time_zone (exclusive).")
    as_of: datetime = Field(
        description="When the figures were read. Everything committed before it is counted."
    )
    period_closed: bool = Field(description="False while end_at is still in the future.")


class AnalyticsSource(StrEnum):
    JOBS = "jobs"
    CREDIT_RESERVATIONS = "credit_reservations"
    ASSETS = "assets"
    VALIDATION_RUNS = "validation_runs"
    APPROVALS = "approvals"
    PUBLICATIONS = "publications"
    SOCIAL_INSIGHTS = "social_insights"
    USAGE_LEDGER = "usage_ledger"


class LiveSource(ApiModel):
    """A source read directly when the request ran: its figures are current as of as_of."""

    status: Literal["live"] = "live"
    source: AnalyticsSource
    as_of: datetime
    latest_record_at: datetime | None = Field(
        description="Newest change in this source inside the window and scope; null when none."
    )
    unsettled_records: int = Field(
        description="Records in the window whose state can still change (e.g. running jobs)."
    )
    complete: bool = Field(
        description="True only when the period is closed and nothing is unsettled, so the "
        "figures for this window will not change."
    )


class UnavailableSource(ApiModel):
    status: Literal["unavailable"] = "unavailable"
    source: AnalyticsSource
    reason: UnavailableReason
    message: str
    depends_on: list[str]


SourceFreshness = Annotated[LiveSource | UnavailableSource, Field(discriminator="status")]


# ---- Generation


class GenerationTotals(ApiModel):
    jobs: int
    succeeded: int
    failed: int
    cancelled: int
    unknown: int = Field(description="Outcome unknown at the provider; credits stay held.")
    needs_review: int
    in_progress: int = Field(description="Queued, running, waiting or cancel requested.")
    failed_attempts: int = Field(
        description="Provider calls that were refused or failed before the provider accepted "
        "the request (jobs.attempt_count): retried ones and the one that failed a job."
    )
    jobs_with_failed_attempts: int
    success_rate: float | None = Field(
        description="succeeded / (succeeded + failed); null when neither happened."
    )
    assets_generated: int = Field(description="Stored images produced by these jobs.")


class StateCount(ApiModel):
    state: ExecutionState
    jobs: int


class DurationStats(ApiModel):
    """Created to completed, for succeeded jobs only. Null when there were none."""

    sample_jobs: int
    mean_ms: int | None
    p50_ms: int | None
    p95_ms: int | None
    max_ms: int | None


class FailureCodeCount(ApiModel):
    failure_code: str
    jobs: int


class ModelUsage(ApiModel):
    provider: str | None
    model: str | None
    jobs: int
    succeeded: int
    failed: int
    unknown: int


class GenerationDay(ApiModel):
    day: date = Field(description="Local day in the window's time_zone.")
    jobs: int
    succeeded: int
    failed: int


class CreditTotals(ApiModel):
    """Generation credits (integer units, not money) held for the jobs in scope."""

    reservations: int
    reserved: int
    held: int = Field(description="Kept after an unknown outcome until settled.")
    committed: int
    released: int
    units_reserved: int
    units_committed: int
    units_outstanding: int = Field(description="Units still reserved or held.")


class SpendByModel(ApiModel):
    provider: str | None
    model: str | None
    ledger_committed_usd: UsdAmount
    provider_reported_usd: UsdAmount
    estimate_only_usd: UsdAmount
    reserved_usd: UsdAmount


class GenerationSpend(ApiModel):
    """Provider spend from the NRC-6 spend ledger (jobs.provider_spend_state), as USD decimals.

    The ledger keeps integer micro-USD; each amount here is that value divided by 1,000,000
    exactly. ledger_committed = provider_reported + estimate_only, and summed over every tenant
    it equals provider_spend.committed_usd_micros. An estimate is never reported as actual cost.
    """

    status: Literal["available"] = "available"
    currency: Literal["USD"] = "USD"
    ledger_committed_usd: UsdAmount
    ledger_committed_jobs: int
    provider_reported_usd: UsdAmount = Field(
        description="Committed jobs whose provider status stated the cost."
    )
    provider_reported_jobs: int
    estimate_only_usd: UsdAmount = Field(
        description="Committed jobs with no stated cost: their pre-submit estimate, not actual."
    )
    estimate_only_jobs: int
    reserved_usd: UsdAmount = Field(
        description="Estimates still reserved: in flight, or outcome unknown."
    )
    reserved_jobs: int
    released_jobs: int = Field(description="Reservations released: the provider billed nothing.")
    unreserved_jobs: int = Field(
        description="Jobs that never reserved spend (not submitted yet, or stopped before)."
    )
    by_model: list[SpendByModel]
    confirmed_billed: Unavailable
    cost_per_usable_output: Unavailable


class GenerationAnalytics(ApiModel):
    window: AnalyticsWindow
    sources: list[SourceFreshness]
    totals: GenerationTotals
    by_state: list[StateCount]
    durations: DurationStats
    top_failure_codes: list[FailureCodeCount] = Field(description="At most 10, most frequent.")
    by_model: list[ModelUsage] = Field(description="At most 20, most used.")
    daily: list[GenerationDay] = Field(description="Every day of the window, zero days included.")
    credits: CreditTotals
    spend: Annotated[GenerationSpend | Unavailable, Field(discriminator="status")]


# ---- Validation


class OutcomeCounts(ApiModel):
    runs: int
    finished: int = Field(description="Runs with an outcome.")
    passed: int
    failed: int
    needs_review: int
    pass_rate: float | None = Field(description="passed / finished; null when finished is 0.")
    fail_rate: float | None
    needs_review_rate: float | None


class InputKindOutcomes(OutcomeCounts):
    status: Literal["available"] = "available"
    input_kind: ValidationInputKind


class RuleIssue(ApiModel):
    rule_id: str
    mandatory: bool = Field(description="Mandatory in at least one counted run.")
    failed: int
    needs_review: int
    unable_to_assess: int


class CoverageGapCount(ApiModel):
    rule_id: str | None = Field(description="Null for gaps that cover the whole run.")
    gaps: int


class CoverageSummary(ApiModel):
    runs_with_gaps: int
    gaps_total: int
    runs_without_policy_context: int
    by_rule: list[CoverageGapCount] = Field(description="At most 10, most frequent.")


class CorrectionCycles(ApiModel):
    """Per checked item (one creative's brief or text): how it got to PASS inside the window."""

    items_checked: int
    passed_first_run: int
    passed_after_correction: int
    not_passed: int
    revalidation_runs: int = Field(description="Runs after an item's first run.")


class ValidationDay(ApiModel):
    day: date
    runs: int
    passed: int
    failed: int
    needs_review: int


class ValidationAnalytics(ApiModel):
    window: AnalyticsWindow
    sources: list[SourceFreshness]
    totals: OutcomeCounts
    by_input_kind: list[InputKindOutcomes] = Field(description="brief and text.")
    image: Annotated[InputKindOutcomes | Unavailable, Field(discriminator="status")]
    rule_issues: list[RuleIssue] = Field(description="At most 20, most failures first.")
    rules_with_issues: int = Field(description="All rules with an issue, beyond the 20 shown.")
    coverage: CoverageSummary
    corrections: CorrectionCycles
    daily: list[ValidationDay]


# ---- Social


class AnalyticsNetwork(StrEnum):
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    THREADS = "threads"
    TIKTOK = "tiktok"
    LINKEDIN = "linkedin"
    YOUTUBE = "youtube"
    PINTEREST = "pinterest"
    SNAPCHAT = "snapchat"


class CanonicalMetric(StrEnum):
    VIEWS = "views"
    IMPRESSIONS = "impressions"
    REACH = "reach"
    REACTIONS = "reactions"
    COMMENTS = "comments"
    SHARES = "shares"
    SAVES = "saves"
    CLICKS = "clicks"
    WATCH_TIME = "watch_time"


class MetricSupport(StrEnum):
    SUPPORTED = "supported"
    # Only some formats, or special access/app review.
    RESTRICTED = "restricted"
    UNSUPPORTED = "unsupported"
    # The official docs could not be checked for this one; treat as unavailable.
    UNVERIFIED = "unverified"


class MetricCapability(ApiModel):
    metric: CanonicalMetric
    support: MetricSupport
    provider_metrics: list[str]
    note: str | None = None


class ChannelCapability(ApiModel):
    network: AnalyticsNetwork
    api: str
    api_version: str
    checked_on: date
    connector_ticket: str
    collecting: bool = Field(description="False until the connector and its insights poll ship.")
    metrics: list[MetricCapability]
    notes: list[str]
    docs: list[str]


class SocialAnalytics(ApiModel):
    window: AnalyticsWindow
    sources: list[SourceFreshness]
    approvals: Unavailable
    publications: Unavailable
    engagement: Unavailable
    per_post_usage: Unavailable
    cost_per_published_post: Unavailable
    channel_capabilities: list[ChannelCapability]
