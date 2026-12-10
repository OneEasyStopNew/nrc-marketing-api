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
from app.models.enums import enum_column
from app.schemas.analytics import CanonicalMetric

# Every figure here is Meta's lifetime value of the post at collection time.
LIFETIME: Final = "lifetime"
ERROR_MESSAGE_MAX_CHARS: Final = 300


class PostStatus(StrEnum):
    # Collected on schedule while the post is inside the backfill window.
    ACTIVE = "ACTIVE"
    # Meta says the post no longer exists: collection stops, stored figures stay.
    DELETED = "DELETED"
    # A Story's insights end with the Story (24 hours): collection stops, stored figures stay.
    STORY_EXPIRED = "STORY_EXPIRED"
    # A format whose insights the collector doesn't read (Facebook Page Stories).
    UNSUPPORTED = "UNSUPPORTED"


class CollectionError(StrEnum):
    """Why the last collection of a post gave no figures. Earlier figures stay."""

    # The account was not granted the insights permissions (see the account's granted_scopes).
    PERMISSION_MISSING = "PERMISSION_MISSING"
    # Meta refused the stored token (expired or revoked), or the account is not connected.
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - an error code, not a secret
    # The stored token can't be decrypted (wrong TOKEN_ENCRYPTION_KEY, or damaged).
    TOKEN_UNREADABLE = "TOKEN_UNREADABLE"  # noqa: S105 - an error code, not a secret
    ACCOUNT_NOT_CONNECTED = "ACCOUNT_NOT_CONNECTED"
    # Meta's rate limits; the post is tried again after a backoff.
    THROTTLED = "THROTTLED"
    # Any other Meta failure, or no answer.
    META_ERROR = "META_ERROR"


class MetricStatus(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class MetricUnavailableReason(StrEnum):
    """Why one metric of one post has no value. A value is never stored as 0 for these."""

    # Meta doesn't report this metric for this post's format or network.
    UNSUPPORTED_METRIC = "UNSUPPORTED_METRIC"
    # Meta answered without the metric (Instagram figures can take up to 48 hours).
    DATA_DELAYED = "DATA_DELAYED"
    # The values below come from the post's collection row, not from a snapshot.
    NOT_COLLECTED_YET = "NOT_COLLECTED_YET"
    PERMISSION_MISSING = "PERMISSION_MISSING"
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - a reason code, not a secret
    TOKEN_UNREADABLE = "TOKEN_UNREADABLE"  # noqa: S105 - a reason code, not a secret
    ACCOUNT_NOT_CONNECTED = "ACCOUNT_NOT_CONNECTED"
    THROTTLED = "THROTTLED"
    META_ERROR = "META_ERROR"
    POST_DELETED = "POST_DELETED"
    STORY_EXPIRED = "STORY_EXPIRED"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"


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
    post_status: Mapped[PostStatus] = mapped_column(enum_column(PostStatus))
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
