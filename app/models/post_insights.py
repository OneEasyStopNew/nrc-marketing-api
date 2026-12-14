# Engagement of published posts (NRC-45), collected from Meta's official insights APIs for
# Facebook Page posts and Instagram media. Aggregates Meta reports about our own posts only;
# nothing about a person who saw or reacted to a post is stored.

from datetime import date, datetime
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.channel_accounts import AccountChannel
from app.models.enums import (
    CanonicalMetric,
    CollectionError,
    InsightPostStatus,
    MetricUnavailableReason,
    enum_column,
)

# Every figure here is Meta's lifetime value of the post at collection time.
LIFETIME: Final = "lifetime"
ERROR_MESSAGE_MAX_CHARS: Final = 300


class MetricStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class PostInsightCollection(Base):
    """Collection state of one published post: schedule, last error, backoff and status.

    One row per publication, written only by the collector. The figures are in
    post_insight_metrics; a failed collection records its error here and never touches them.
    """

    __tablename__ = "post_insight_collections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"], ["publications.tenant_id", "publications.id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    publication_id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_account_id: Mapped[UUID]
    channel: Mapped[AccountChannel] = mapped_column(enum_column(AccountChannel))
    post_status: Mapped[InsightPostStatus] = mapped_column(enum_column(InsightPostStatus))
    last_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The last collection that stored figures, and whether every metric was available then.
    last_collected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_complete: Mapped[bool] = mapped_column(default=False)
    last_error_code: Mapped[CollectionError | None] = mapped_column(enum_column(CollectionError))
    last_error_message: Mapped[str | None] = mapped_column(String(ERROR_MESSAGE_MAX_CHARS))
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    api_version: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PostInsightMetric(Base):
    """One metric of one post as Meta reported it on one UTC day (a snapshot).

    Keyed by post, metric, period and snapshot day: collecting the same day again overwrites the
    row, so a replayed or overlapping run never adds a second value. The API reads the newest
    snapshot of each metric.
    """

    __tablename__ = "post_insight_metrics"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint(
            "tenant_id",
            "publication_id",
            "metric",
            "period",
            "snapshot_date",
            name="uq_post_insight_metrics_snapshot",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"], ["publications.tenant_id", "publications.id"]
        ),
        # A value is stored only for an available metric, and an unavailable one says why.
        CheckConstraint(
            "(status = 'AVAILABLE' AND value IS NOT NULL AND value >= 0"
            " AND unavailable_reason IS NULL)"
            " OR (status = 'UNAVAILABLE' AND value IS NULL AND unavailable_reason IS NOT NULL)",
            name="value_matches_status",
        ),
        Index(
            "ix_post_insight_metrics_latest",
            "tenant_id",
            "publication_id",
            "metric",
            "collected_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    publication_id: Mapped[UUID]
    metric: Mapped[CanonicalMetric] = mapped_column(enum_column(CanonicalMetric))
    # Meta's own name for it, e.g. post_media_view or saved.
    provider_metric: Mapped[str] = mapped_column(String(64))
    period: Mapped[str] = mapped_column(String(16))
    snapshot_date: Mapped[date] = mapped_column(Date)
    status: Mapped[MetricStatus] = mapped_column(enum_column(MetricStatus))
    value: Mapped[int | None] = mapped_column(BigInteger)
    unavailable_reason: Mapped[MetricUnavailableReason | None] = mapped_column(
        enum_column(MetricUnavailableReason)
    )
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    api_version: Mapped[str] = mapped_column(String(16))
