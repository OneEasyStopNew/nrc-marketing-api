# Publications (NRC-14, Instagram NRC-15, carousels and Stories NRC-32): one approved creative
# version sent to one connected channel account, its ordered media items, its dispatch attempts,
# the tenant's emergency pause and per-account backoff. NRC-68: a batch groups the publications
# of one version created together for several accounts.

from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.channel_accounts import AccountChannel
from app.models.enums import enum_column
from app.models.jobs import one_creative_check
from app.schemas.channel_capabilities import ContentType

# Column sizes; writers truncate messages to them.
STATE_MESSAGE_MAX_CHARS = 500
PAUSE_REASON_MAX_CHARS = 500
RESOLUTION_NOTE_MAX_CHARS = 500
PROVIDER_ID_MAX_CHARS = 128
PERMALINK_MAX_CHARS = 2048
# Upper bound of any network's carousel (Instagram allows 20); the registry sets each network's.
MAX_PUBLICATION_ITEMS = 20
# Graph ids: numeric, or "<page>_<post>" for Page posts.
GRAPH_ID_PATTERN: Final = r"^[0-9]{1,64}(_[0-9]{1,64})?$"
# The carrier job kind (jobs.kind). Not a JobKind: /creative-jobs must never accept it.
PUBLICATION_JOB_KIND: Final = "publication"
# NRC-68: accounts one batch (and one approval) may cover.
MAX_BATCH_ACCOUNTS: Final = 10


class PublicationState(StrEnum):
    """Where a publication is. Shown to the UI, so the values are part of the API.

    QUEUED/SCHEDULED wait for dispatch; VALIDATING re-checks everything from the source tables;
    SUBMITTING means the provider call may be in flight; PROCESSING means the provider accepted it
    and has not confirmed it yet. PUBLISHED is set only on the provider's confirmation. BLOCKED
    means a check refused dispatch (nothing was sent). UNKNOWN means the provider may have the
    post: it is reconciled by recorded ids or by an operator, never sent again blindly.
    """

    QUEUED = "QUEUED"
    SCHEDULED = "SCHEDULED"
    VALIDATING = "VALIDATING"
    SUBMITTING = "SUBMITTING"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


class PublicationBatch(Base):
    """NRC-68: one POST /publication-batches, which created one publication per account in one
    transaction. Insert-only; each publication keeps its own state, attempts and retry.
    channel_account_ids is the request order, the order the batch lists its publications in."""

    __tablename__ = "publication_batches"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
        ),
        ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]),
        CheckConstraint(
            f"cardinality(channel_account_ids) BETWEEN 1 AND {MAX_BATCH_ACCOUNTS}",
            name="account_count",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    creative_version: Mapped[int]
    approval_id: Mapped[UUID]
    channel_account_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid()))
    correlation_id: Mapped[str] = mapped_column(String(128))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Publication(Base):
    """One request to publish one creative version to one channel account.

    The database is the schedule authority: dispatch_at (UTC) is when it is due, and
    schedule_version changes on every reschedule, cancel and retry, so a dispatch event carrying
    an older version is suppressed. scheduled_local_time and timezone keep what the person chose.
    """

    __tablename__ = "publications"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
        ),
        ForeignKeyConstraint(["tenant_id", "asset_id"], ["assets.tenant_id", "assets.id"]),
        ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]),
        # A validation-only creative version (NRC-40) instead of a generated one: one of the two.
        ForeignKeyConstraint(
            ["tenant_id", "client_creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
        ),
        ForeignKeyConstraint(
            ["client_creative_id", "client_creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        CheckConstraint(one_creative_check(), name="one_creative"),
        ForeignKeyConstraint(
            ["tenant_id", "batch_id"], ["publication_batches.tenant_id", "publication_batches.id"]
        ),
        CheckConstraint(
            "(publish_now AND scheduled_local_time IS NULL AND timezone IS NULL)"
            " OR (NOT publish_now AND scheduled_local_time IS NOT NULL AND timezone IS NOT NULL)",
            name="schedule_matches_mode",
        ),
        CheckConstraint(
            "(content_type = 'text' AND asset_id IS NULL) OR (content_type <> 'text'"
            " AND asset_id IS NOT NULL)",
            name="media_matches_content_type",
        ),
        CheckConstraint(
            "permalink_url IS NULL OR state = 'PUBLISHED'", name="permalink_only_when_published"
        ),
        # One live publication per version and account; a cancelled one may be replaced.
        Index(
            "uq_publications_active",
            "tenant_id",
            "creative_id",
            "creative_version",
            "channel_account_id",
            unique=True,
            postgresql_where=text("state <> 'CANCELLED'"),
        ),
        Index(
            "uq_publications_active_client",
            "tenant_id",
            "client_creative_id",
            "client_creative_version",
            "channel_account_id",
            unique=True,
            postgresql_where=text("client_creative_id IS NOT NULL AND state <> 'CANCELLED'"),
        ),
        Index("ix_publications_tenant_id_created_at", "tenant_id", "created_at"),
        # NRC-45: post insights due and the social analytics read confirmed posts by time.
        Index(
            "ix_publications_published",
            "tenant_id",
            "published_at",
            postgresql_where=text("state = 'PUBLISHED'"),
        ),
        Index(
            "ix_publications_tenant_id_batch_id",
            "tenant_id",
            "batch_id",
            postgresql_where=text("batch_id IS NOT NULL"),
        ),
        # The schedule reconciler scans only publications still waiting or in flight.
        Index(
            "ix_publications_due",
            "dispatch_at",
            postgresql_where=text(
                "state IN ('QUEUED', 'SCHEDULED', 'VALIDATING', 'SUBMITTING', 'PROCESSING')"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID | None]
    creative_version: Mapped[int | None]
    client_creative_id: Mapped[UUID | None]
    client_creative_version: Mapped[int | None]
    # The NRC-12 approval this publishes. The dispatch guard re-checks it, its manifest hash and
    # its placement before every send.
    approval_id: Mapped[UUID]
    approval_manifest_hash: Mapped[str] = mapped_column(String(64))
    # NRC-68: the batch it was created in; null for a publication created on its own.
    batch_id: Mapped[UUID | None]
    channel_account_id: Mapped[UUID]
    channel: Mapped[AccountChannel] = mapped_column(enum_column(AccountChannel))
    content_type: Mapped[ContentType] = mapped_column(enum_column(ContentType))
    # The single image or video; for a carousel or multi-photo post the first item (the rest are
    # in publication_items, in the approved order).
    asset_id: Mapped[UUID | None]
    state: Mapped[PublicationState] = mapped_column(enum_column(PublicationState))
    # Why it is BLOCKED, FAILED or UNKNOWN (a code the UI switches on), or why it waits.
    state_code: Mapped[str | None] = mapped_column(String(64))
    state_message: Mapped[str | None] = mapped_column(String(STATE_MESSAGE_MAX_CHARS))
    # Bumped on every change: the ETag that reschedule, cancel and retry check (If-Match).
    version: Mapped[int] = mapped_column(server_default=text("1"))
    schedule_version: Mapped[int] = mapped_column(server_default=text("1"))
    publish_now: Mapped[bool]
    # The person's wall-clock choice and its IANA zone; dispatch_at is the resolved UTC instant.
    scheduled_local_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    timezone: Mapped[str | None] = mapped_column(String(64))
    dispatch_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    capability_version: Mapped[str] = mapped_column(String(64))
    # What app.services.dispatch_gate.evaluate allowed at scheduling (NRC-31), handed back to
    # check_dispatch right before sending.
    dispatch_authorization: Mapped[dict[str, object]] = mapped_column(JSONB)
    # No foreign key: publications and attempts reference each other.
    current_attempt_id: Mapped[UUID | None]
    attempt_count: Mapped[int] = mapped_column(server_default=text("0"))
    provider_post_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    provider_media_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    # Set only from the provider's confirmation of the published post.
    permalink_url: Mapped[str | None] = mapped_column(String(PERMALINK_MAX_CHARS))
    # True when the last send went to the labelled simulator (PUBLISHING_MODE=simulator, the
    # demo fallback): nothing was posted to Facebook.
    simulated: Mapped[bool] = mapped_column(server_default=text("false"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unknown_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # X-Request-Id of the request that created it; the worker logs it with every step.
    correlation_id: Mapped[str] = mapped_column(String(128))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    cancelled_by: Mapped[str | None] = mapped_column(String(128))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PublicationAttempt(Base):
    """One try at delivering a publication, carried by its own durable job (jobs.kind
    'publication') and the outbox events of that job.

    Created with the publication (attempt 1) or by an explicit retry, always before the API
    answers. Provider ids are recorded as soon as the provider returns them, so an unclear
    outcome can be reconciled by lookup instead of a second submit.
    """

    __tablename__ = "publication_attempts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("publication_id", "number"),
        UniqueConstraint("job_id"),
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"], ["publications.tenant_id", "publications.id"]
        ),
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    publication_id: Mapped[UUID]
    number: Mapped[int]
    job_id: Mapped[UUID]
    state: Mapped[PublicationState] = mapped_column(enum_column(PublicationState))
    # create or retry (who asked for this attempt).
    trigger: Mapped[str] = mapped_column(String(16))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    validating_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Metric: how long after due_at the first provider call started, in milliseconds.
    due_to_submit_ms: Mapped[int | None]
    # Submits refused by the provider before acceptance (rate limits, connect errors).
    submit_tries: Mapped[int] = mapped_column(server_default=text("0"))
    provider_post_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    # Photo id (image) or video id (video), recorded before anything else is sent.
    provider_media_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    # Instagram (NRC-15): the media container, committed before it is polled or published, so a
    # restart resumes with it and a lost publish answer is looked up by it. provider_post_id is
    # the IG media id once media_publish answered.
    provider_container_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    # NRC-32: the provider id of each media item, in item order (Instagram carousel item
    # containers, Facebook unpublished photos). Each is committed before the next provider call.
    provider_child_ids: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(PROVIDER_ID_MAX_CHARS))
    )
    # Committed right before the call that can make the post visible (Instagram media_publish,
    # NRC-32's Facebook multi-photo feed post and Page Story publish): from then on the post may
    # be live, so this attempt is reconciled, never sent again. Null means nothing is visible yet.
    publish_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Threads, LinkedIn and X (NRC-34/36/71): the publisher's step progress (provider ids, the
    # "post requested" mark), stored after every step and before the next provider call.
    provider_progress: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    # x-fb-trace-id of the last provider answer, for redacted traces and Meta support.
    provider_trace_id: Mapped[str | None] = mapped_column(String(PROVIDER_ID_MAX_CHARS))
    # True when this attempt was sent to the labelled simulator, not to Facebook.
    simulated: Mapped[bool] = mapped_column(server_default=text("false"))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    failure_message: Mapped[str | None] = mapped_column(String(STATE_MESSAGE_MAX_CHARS))
    # submit, lookup or operator: what established the final outcome.
    outcome_source: Mapped[str | None] = mapped_column(String(16))
    resolved_by: Mapped[str | None] = mapped_column(String(128))
    # Free text from the operator: shown in the API, never logged.
    resolution_note: Mapped[str | None] = mapped_column(String(RESOLUTION_NOTE_MAX_CHARS))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PublicationItem(Base):
    """One media item of a carousel or multi-photo publication, in the approved order (NRC-32).

    Written with the publication and never changed. Position 0 is also publications.asset_id.
    """

    __tablename__ = "publication_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "publication_id", "asset_id"),
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"], ["publications.tenant_id", "publications.id"]
        ),
        ForeignKeyConstraint(["tenant_id", "asset_id"], ["assets.tenant_id", "assets.id"]),
        CheckConstraint(
            f"position BETWEEN 0 AND {MAX_PUBLICATION_ITEMS - 1}", name="position_in_range"
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    publication_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    asset_id: Mapped[UUID]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TenantPublishingPause(Base):
    """A tenant's emergency publishing pause. While paused, nothing of the tenant is dispatched.

    The row stays after a resume (paused false) so the last change is visible.
    """

    __tablename__ = "tenant_publishing_pauses"

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    paused: Mapped[bool]
    # Free text: shown in the API, never logged.
    reason: Mapped[str | None] = mapped_column(String(PAUSE_REASON_MAX_CHARS))
    changed_by: Mapped[str] = mapped_column(String(128))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PublicationAccountBackoff(Base):
    """Per-account backoff after provider throttling or repeated transient failures.

    Written only by the worker. While blocked_until is in the future the account's dispatches
    wait, so one failing Page does not hold up the others.
    """

    __tablename__ = "publication_account_backoff"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    channel_account_id: Mapped[UUID] = mapped_column(primary_key=True)
    blocked_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consecutive_failures: Mapped[int]
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
