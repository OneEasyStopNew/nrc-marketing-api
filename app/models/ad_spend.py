# Ad spend and results synced from the Meta Marketing API (NRC-54), per social set.
#
# Everything here is an aggregate Meta reports about our own campaigns and ads: spend,
# impressions, clicks, results and statuses. Nothing about a patient, lead or person is stored or
# sent. Campaigns and ads are keyed by Meta's ids, so NRC-52's campaigns (created from approved
# posts) can link to these rows by meta_campaign_id without a change here.
#
# Money (spend, budgets) is in the ad account's currency, in major units (12.34 USD), as Meta's
# Insights API reports spend; budgets are converted from Meta's minor units when synced.

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column

# Spend and budgets: up to 99,999,999,999,999.9999 in major units.
MONEY = Numeric(18, 4)


class SyncOutcome(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    # Meta answered with an error (or not at all); the last good figures are kept.
    FAILED = "FAILED"
    # Meta's rate limits: the sync waits for Meta's estimate (or a backoff) before trying again.
    THROTTLED = "THROTTLED"


class SyncTrigger(StrEnum):
    SCHEDULED = "SCHEDULED"
    # An admin asked for a sync now (POST .../ad-spend/sync); the worker ran it.
    MANUAL = "MANUAL"


class SyncErrorCode(StrEnum):
    """Why the last sync attempt failed. The stored figures are the last good ones."""

    # Meta answered with an error (or not at all).
    META_ERROR = "META_ERROR"
    # Meta's rate limits, or our own usage ceiling, stopped the report.
    THROTTLED = "THROTTLED"
    # Meta refused the stored token; NRC-51's health check marks the ad account.
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - an error code, not a secret
    # More pages than REPORT_MAX_PAGES: nothing partial is stored.
    REPORT_TOO_LARGE = "REPORT_TOO_LARGE"
    # The stored token can't be decrypted (wrong TOKEN_ENCRYPTION_KEY, or damaged).
    TOKEN_UNREADABLE = "TOKEN_UNREADABLE"  # noqa: S105 - an error code, not a secret
    # Anything else (database error, a bug); logged with its traceback.
    INTERNAL_ERROR = "INTERNAL_ERROR"
    # Stopped before it finished (the job shut down); the set is free and tried again soon.
    CANCELLED = "CANCELLED"


class MetricLevel(StrEnum):
    CAMPAIGN = "CAMPAIGN"
    AD = "AD"


class BudgetType(StrEnum):
    DAILY = "DAILY"
    LIFETIME = "LIFETIME"
    NONE = "NONE"


class BudgetLevel(StrEnum):
    # Campaign budget (Advantage campaign budget) or the sum of the active ad sets' budgets.
    CAMPAIGN = "CAMPAIGN"
    AD_SET = "AD_SET"
    NONE = "NONE"


class PacingState(StrEnum):
    ON_TRACK = "ON_TRACK"
    # Spend is at least (1 + AD_PACING_TOLERANCE_PCT/100) times the prorated budget.
    AHEAD = "AHEAD"
    # Spend is above the whole budget (today's for daily budgets, the flight's for lifetime).
    OVER_BUDGET = "OVER_BUDGET"
    # No budget Meta reports that pacing can be measured against (or mixed ad set budgets).
    NO_BUDGET = "NO_BUDGET"
    # Not delivering: paused, archived, with issues, or outside its flight.
    NOT_RUNNING = "NOT_RUNNING"


ALERT_STATES = frozenset({PacingState.AHEAD, PacingState.OVER_BUDGET})


class AdSpendSync(Base):
    """Sync state of one social set's ad account: freshness, last error, backoff and lease.

    One row per social set. When the set is bound to a different ad account the coverage starts
    again. A failed or throttled sync records the error here and never touches the metrics.
    """

    __tablename__ = "ad_spend_syncs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "social_set_id"),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    # The Meta ad account the coverage below belongs to.
    ad_account_id: Mapped[str] = mapped_column(String(64))
    # A sync in progress holds the lease; another one skips the set. A sync writes only while
    # the lease is still the one it took (a late sync never writes over a newer one).
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outcome: Mapped[SyncOutcome | None] = mapped_column(enum_column(SyncOutcome))
    last_trigger: Mapped[SyncTrigger | None] = mapped_column(enum_column(SyncTrigger))
    last_error_code: Mapped[SyncErrorCode | None] = mapped_column(enum_column(SyncErrorCode))
    last_error_message: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # The scheduler syncs the set again from then on (interval after a success, backoff after a
    # failure, Meta's estimate when throttled).
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # An admin asked for a sync at this time; the worker takes the set first and clears it.
    manual_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Days (in the ad account's time zone) the stored daily figures cover.
    synced_from_date: Mapped[date | None] = mapped_column(Date)
    synced_to_date: Mapped[date | None] = mapped_column(Date)
    # Highest rate-limit use Meta reported in the last sync, in percent.
    peak_usage_pct: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdCampaign(Base):
    # A campaign of the social set's ad account, as Meta last reported it, with its pacing.

    __tablename__ = "ad_campaigns"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "meta_campaign_id",
            name="uq_ad_campaigns_meta_campaign",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    ad_account_id: Mapped[str] = mapped_column(String(64))
    # Meta's campaign id: the link NRC-52's campaigns will use.
    meta_campaign_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(400))
    objective: Mapped[str | None] = mapped_column(String(64))
    configured_status: Mapped[str] = mapped_column(String(32))
    effective_status: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(3))
    budget_type: Mapped[BudgetType] = mapped_column(enum_column(BudgetType))
    budget_level: Mapped[BudgetLevel] = mapped_column(enum_column(BudgetLevel))
    budget_amount: Mapped[Decimal | None] = mapped_column(MONEY)
    start_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Spend since the campaign began (Insights date_preset=maximum), as of the last sync.
    lifetime_spend: Mapped[Decimal] = mapped_column(MONEY)
    pacing_state: Mapped[PacingState] = mapped_column(enum_column(PacingState))
    pacing_ratio: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    pacing_expected_spend: Mapped[Decimal | None] = mapped_column(MONEY)
    pacing_actual_spend: Mapped[Decimal | None] = mapped_column(MONEY)
    pacing_evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # When an "ahead of budget" email was last queued for the campaign (NRC-100); NULL means never.
    pacing_email_queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # An alert email about the current pacing_state is still to be queued. Written with the state,
    # so a failure to queue it is made up for by the next sync, which sees no change of state.
    pacing_email_owed: Mapped[bool] = mapped_column(server_default=false())
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Meta listed it in the last successful sync at this time; older means no longer listed.
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdCampaignAd(Base):
    # An ad of the social set's ad account, with its status as Meta last reported it.

    __tablename__ = "ad_campaign_ads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "meta_ad_id",
            name="uq_ad_campaign_ads_meta_ad",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
        Index(
            "ix_ad_campaign_ads_campaign",
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "meta_campaign_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    ad_account_id: Mapped[str] = mapped_column(String(64))
    meta_ad_id: Mapped[str] = mapped_column(String(64))
    meta_campaign_id: Mapped[str] = mapped_column(String(64))
    meta_adset_id: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(400))
    configured_status: Mapped[str] = mapped_column(String(32))
    effective_status: Mapped[str] = mapped_column(String(32))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdDailyMetric(Base):
    """One day of one campaign or ad, in the ad account's time zone, as Meta last reported it.

    A sync replaces every row of the days it read, so syncing a day again overwrites it and never
    adds to it.
    """

    __tablename__ = "ad_daily_metrics"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "level",
            "meta_object_id",
            "metric_date",
            name="uq_ad_daily_metrics_day",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
        Index(
            "ix_ad_daily_metrics_window",
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "level",
            "metric_date",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    ad_account_id: Mapped[str] = mapped_column(String(64))
    level: Mapped[MetricLevel] = mapped_column(enum_column(MetricLevel))
    # The campaign's id (level CAMPAIGN) or the ad's id (level AD).
    meta_object_id: Mapped[str] = mapped_column(String(64))
    meta_campaign_id: Mapped[str] = mapped_column(String(64))
    metric_date: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    spend: Mapped[Decimal] = mapped_column(MONEY)
    impressions: Mapped[int] = mapped_column(BigInteger)
    clicks: Mapped[int] = mapped_column(BigInteger)
    # Meta's "results" for the campaign's objective; null when Meta reports none.
    results: Mapped[int | None] = mapped_column(BigInteger)
    result_indicator: Mapped[str | None] = mapped_column(String(200))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
