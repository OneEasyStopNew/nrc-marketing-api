# Durable background jobs, the outbox that drives the worker, and per-job credit reservations.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from app.core.trace_context import with_trace_context
from app.db.base import Base
from app.models.enums import (
    ActualCostSource,
    EstimateBasis,
    ExecutionState,
    JobStage,
    enum_column,
)

# jobs.failure_message column size; writers truncate to it.
FAILURE_MESSAGE_MAX_CHARS = 500
# job_operator_actions column sizes; the operator endpoints validate input against them.
OPERATOR_MAX_CHARS = 128
OPERATOR_SUB_MAX_CHARS = 128
REASON_MAX_CHARS = 500
# Outbox events that belong to no job: domain changes, and analytics exports (NRC-45), whose
# export row is their own record. A prefix up to the first dot: "study" alone is not one.
JOB_ID_UNLESS_DOMAIN_EVENT = (
    "job_id IS NOT NULL OR event_type ~ '^(policy_bundle|study|draft|analytics_export)\\.'"
)


# The rows a validation-only creative (NRC-40) may own: its image checks (NRC-8), video checks
# (NRC-9), caption checks and cross-media checks (NRC-7), and its publications. SQL for the
# one_creative CHECKs; migrations e5b8d2c4a917 and a4c8e2b6d913 write the same text.
CLIENT_JOB_KINDS = (
    "kind IN ('cross_media_validation', 'image_validation', 'text_validation',"
    " 'video_validation', 'publication')"
)
CLIENT_RUN_KINDS = "input_kind IN ('image', 'text', 'video')"


def one_creative_check(client_only: str | None = None) -> str:
    # A generated creative version, or a validation-only one (NRC-40), never both and never
    # neither. jobs and validation_runs allow the validation-only owner only for client_only rows.
    client = (
        "creative_id IS NULL AND creative_version IS NULL"
        " AND client_creative_id IS NOT NULL AND client_creative_version IS NOT NULL"
    )
    if client_only is not None:
        client = f"{client} AND {client_only}"
    return (
        "(creative_id IS NOT NULL AND creative_version IS NOT NULL"
        " AND client_creative_id IS NULL AND client_creative_version IS NULL)"
        f" OR ({client})"
    )


class ReservationState(StrEnum):
    RESERVED = "RESERVED"
    # Provider outcome unknown: the credits stay counted until an operator or reconcile settles it.
    HELD = "HELD"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"


class OperatorAction(StrEnum):
    # What an operator did to a job that waited for one (app.services.job_operations).
    REPLAY = "replay"
    SETTLE_BILLED = "settle_billed"
    SETTLE_NOT_BILLED = "settle_not_billed"


class OperatorSource(StrEnum):
    # How an operator action was made. SCRIPT rows (the removed operator script) name a
    # self-declared operator; API rows name the caller's Cognito user (operator_sub).
    SCRIPT = "script"
    API = "api"


class SpendState(StrEnum):
    # This job's share of the global provider budget (provider_spend).
    RESERVED = "RESERVED"
    COMMITTED = "COMMITTED"
    RELEASED = "RELEASED"


class Job(Base):
    """One unit of background work. Generic, so validation runs can reuse it with their own kind.

    State changes go through app.services.jobs.transition (a guarded UPDATE), so a terminal
    state never regresses and a late or duplicate event is ignored.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        # Referenced by assets, so an asset records exactly the version its job generated.
        UniqueConstraint("id", "tenant_id", "creative_id", "creative_version"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "study_snapshot_id"],
            ["study_snapshots.tenant_id", "study_snapshots.id"],
        ),
        # use_alter: jobs and assets reference each other, so this one is added after both exist.
        ForeignKeyConstraint(
            ["tenant_id", "result_asset_id"],
            ["assets.tenant_id", "assets.id"],
            use_alter=True,
        ),
        # Named: the default name is taken by the result_asset_id key above.
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            use_alter=True,
            name="fk_jobs_asset_id_assets",
        ),
        # An image or caption validation job of a validation-only creative (NRC-40) has a client
        # creative version instead; exactly one of the two is set.
        ForeignKeyConstraint(
            ["tenant_id", "client_creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
        ),
        ForeignKeyConstraint(
            ["client_creative_id", "client_creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        CheckConstraint(one_creative_check(CLIENT_JOB_KINDS), name="one_creative"),
        Index(
            "ix_jobs_tenant_id_client_creative",
            "tenant_id",
            "client_creative_id",
            "client_creative_version",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="duration_seconds_positive"
        ),
        Index("ix_jobs_tenant_id_state", "tenant_id", "state"),
        # The asset's foreign key is checked on every asset delete; never a full scan.
        Index("ix_jobs_tenant_id_asset_id", "tenant_id", "asset_id"),
        # Analytics (NRC-45) reads one tenant's jobs over a created_at range.
        Index("ix_jobs_tenant_id_created_at", "tenant_id", "created_at"),
        # provider_in_flight() runs under a lock every submit waits on: never a full scan.
        Index(
            "ix_jobs_provider_in_flight",
            "provider",
            postgresql_where=text("state IN ('RUNNING', 'WAITING_PROVIDER', 'CANCEL_REQUESTED')"),
        ),
        # The hourly usage reconciliation (NRC-42) reads billed jobs over a time range.
        Index(
            "ix_jobs_provider_billed",
            "provider",
            text("COALESCE(completed_at, updated_at)"),
            postgresql_where=text("provider_spend_state = 'COMMITTED'"),
        ),
        # An equal validation request looks for an in-flight job to join (F74).
        Index(
            "ix_jobs_active_reuse_key",
            "tenant_id",
            "reuse_key",
            postgresql_where=text("reuse_key IS NOT NULL AND state IN ('QUEUED', 'RUNNING')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    # A JobKind value (app.schemas.jobs); plain text so a new kind needs no migration.
    kind: Mapped[str] = mapped_column(String(32))
    # NULL only for a validation-only creative's image or caption validation (client_creative_*
    # set).
    creative_id: Mapped[UUID | None]
    creative_version: Mapped[int | None]
    client_creative_id: Mapped[UUID | None]
    client_creative_version: Mapped[int | None]
    study_snapshot_id: Mapped[UUID]
    study_snapshot_version: Mapped[int]
    policy_bundle_version: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[ExecutionState] = mapped_column(enum_column(ExecutionState))
    stage: Mapped[JobStage | None] = mapped_column(enum_column(JobStage))
    attempt_count: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int]
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(100))
    # "nrc-job-<job id>", set at accept and resent unchanged on every submit, so the provider
    # never bills twice. Older jobs hold a random UUID in text form.
    provider_idempotency_key: Mapped[str | None] = mapped_column(String(255))
    provider_request_id: Mapped[str | None] = mapped_column(String(200))
    # Validation jobs: the reuse key of the run they will store, so an equal request made while
    # this one is queued or running joins it instead of paying again (F74). NULL for others.
    reuse_key: Mapped[str | None] = mapped_column(String(64))
    # Provider's price estimate taken before the first submit, in micro-USD (integer money).
    provider_cost_estimate_usd_micros: Mapped[int | None] = mapped_column(BigInteger)
    # Whether that estimate is the provider's quote or the configured reserve for a model with no
    # dollar quote (NRC-43). Set with the estimate; NULL for jobs priced before this column.
    provider_estimate_basis: Mapped[EstimateBasis | None] = mapped_column(
        enum_column(EstimateBasis)
    )
    # The style template (app.services.providers.prompt_templates) the request was priced with,
    # set together with the estimate. NULL: the brief was sent as typed (every job from before
    # this column, and any model without a template). A same-key resend reads it, so changing
    # GENERATION_PROMPT_TEMPLATES_ENABLED never changes the body of a request already priced.
    prompt_template_version: Mapped[str | None] = mapped_column(String(32))
    # What a video job was accepted for (NRC-10), kept so a same-key resend builds the identical
    # request. NULL on image jobs and on every job from before these columns.
    duration_seconds: Mapped[int | None] = mapped_column(SmallInteger)
    audio: Mapped[bool | None] = mapped_column(Boolean)
    aspect_ratio: Mapped[str | None] = mapped_column(String(8))
    # The provider's reported cost, when its status response states one (micro-USD).
    provider_cost_actual_usd_micros: Mapped[int | None] = mapped_column(BigInteger)
    # Where that cost came from when the usage reconciliation (NRC-42) confirmed it; NULL with a
    # cost set means the status response stated it. Set once, with provider_cost_confirmed_at.
    provider_cost_actual_source: Mapped[ActualCostSource | None] = mapped_column(
        enum_column(ActualCostSource)
    )
    provider_cost_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set with the reservation in provider_spend and changed only by app.services.spend.
    provider_spend_state: Mapped[SpendState | None] = mapped_column(enum_column(SpendState))
    failure_code: Mapped[str | None] = mapped_column(String(64))
    failure_message: Mapped[str | None] = mapped_column(String(FAILURE_MESSAGE_MAX_CHARS))
    result_asset_id: Mapped[UUID | None]
    # Image validation jobs (NRC-8): the exact asset version checked, pinned at accept so a later
    # edit or overlay (a new asset row) never changes what this job reads. NULL for other jobs.
    asset_id: Mapped[UUID | None]
    asset_checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    asset_s3_version_id: Mapped[str | None] = mapped_column(String(1024))
    ocr_engine_version: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxEvent(Base):
    """Work for the connector worker, written in the same transaction as its job.

    The worker leases due rows across tenants only through the lease_outbox_events() database
    function, which returns ids; everything else it reads runs under the job's tenant (RLS).
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
        # Domain change events have no job: policy bundles (NRC-4), studies and drafts (NRC-2).
        # Every other event belongs to a job.
        CheckConstraint(JOB_ID_UNLESS_DOMAIN_EVENT, name="job_id_unless_domain_event"),
        # The lease filters by event type first, so unhandled types are never scanned.
        Index(
            "ix_outbox_events_due",
            "event_type",
            "available_at",
            postgresql_where=text("processed_at IS NULL"),
        ),
        # Live leases per event type, counted by lease_outbox_event_capped() against a job
        # class's cap (NRC-6).
        Index(
            "ix_outbox_events_leased",
            "event_type",
            postgresql_where=text("processed_at IS NULL AND leased_until IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    # NULL only for domain change events (CHECK job_id_unless_domain_event).
    job_id: Mapped[UUID | None]
    event_type: Mapped[str] = mapped_column(String(64))
    # Ids only: never prompts, URLs or provider responses. With tracing on, also the writer's W3C
    # traceparent (ids too), added on insert by _add_trace_context below.
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    # Every lease, polls included (drives the poll backoff).
    attempts: Mapped[int] = mapped_column(default=0)
    # Failures only: a lease that expired unfinished, or no handler. Capped by the job's
    # max_attempts; polls and advisory-lock misses never count.
    failed_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


@event.listens_for(OutboxEvent, "before_insert")
def _add_trace_context(
    mapper: Mapper[OutboxEvent], connection: Connection, target: OutboxEvent
) -> None:
    # Every ORM insert of an event (job accept, cancel, replay, asset hand-off) carries the trace
    # of the request or worker step that wrote it, so the worker continues that trace. Nothing
    # is added when no span is active (tracing off, operator scripts).
    payload = with_trace_context(target.payload)
    if payload != target.payload:
        target.payload = payload


class CreditReservation(Base):
    # Generation credits held for one job, in integer units (separate from money).

    __tablename__ = "credit_reservations"
    __table_args__ = (
        UniqueConstraint("job_id"),
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
        Index("ix_credit_reservations_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    units_reserved: Mapped[int]
    units_committed: Mapped[int] = mapped_column(default=0)
    state: Mapped[ReservationState] = mapped_column(enum_column(ReservationState))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProviderSpend(Base):
    """Running spend per provider across all tenants, checked against GENERATION_GLOBAL_BUDGET_USD.

    No tenant data, so no tenant_id and no RLS (an approved exception, see its migration). Only
    marketing_worker may read or update it, through app.services.spend, inside the transaction of
    a guarded job transition.
    """

    __tablename__ = "provider_spend"
    __table_args__ = (
        CheckConstraint("reserved_usd_micros >= 0", name="reserved_not_negative"),
        CheckConstraint("committed_usd_micros >= 0", name="committed_not_negative"),
    )

    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    # Estimates of jobs that were submitted (or may have been) and are not settled yet.
    reserved_usd_micros: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    # Completed generations: the actual cost when the provider reported one, else the estimate.
    committed_usd_micros: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class JobOperatorAction(Base):
    """Audit trail of operator replays and settlements. Insert-only: no UPDATE, no DELETE grant.

    Written in the same transaction as the change it records, so a change without its row (or the
    reverse) cannot exist. The reason is free text from the operator: never log it.
    """

    __tablename__ = "job_operator_actions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
        Index("ix_job_operator_actions_tenant_id_job_id", "tenant_id", "job_id"),
        # An action made through the API always names the authenticated caller.
        CheckConstraint(
            f"operator_source <> '{OperatorSource.API.value}' OR operator_sub IS NOT NULL",
            name="api_action_has_sub",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    action: Mapped[OperatorAction] = mapped_column(enum_column(OperatorAction))
    # Who acted. API rows: the caller's Cognito username, with its subject in operator_sub.
    # SCRIPT rows (before the operator endpoints): an id the script was given, not a login.
    operator: Mapped[str] = mapped_column(String(OPERATOR_MAX_CHARS))
    operator_sub: Mapped[str | None] = mapped_column(String(OPERATOR_SUB_MAX_CHARS))
    operator_source: Mapped[OperatorSource] = mapped_column(
        enum_column(OperatorSource), server_default=OperatorSource.SCRIPT.value
    )
    reason: Mapped[str] = mapped_column(String(REASON_MAX_CHARS))
    job_state_before: Mapped[ExecutionState] = mapped_column(enum_column(ExecutionState))
    job_state_after: Mapped[ExecutionState] = mapped_column(enum_column(ExecutionState))
    reservation_state_before: Mapped[ReservationState] = mapped_column(
        enum_column(ReservationState)
    )
    reservation_state_after: Mapped[ReservationState] = mapped_column(enum_column(ReservationState))
    # The job.run event a replay added; None for a settlement.
    outbox_event_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
