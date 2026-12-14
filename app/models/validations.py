# Validation runs: one stored, immutable result per check of a creative version.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    ExecutionState,
    Outcome,
    SuggestionState,
    ValidationInputKind,
    ValidationSpendPurpose,
    ValidationSpendState,
    VideoStage,
    enum_column,
)
from app.models.jobs import CLIENT_RUN_KINDS, one_creative_check


class ValidationRun(Base):
    # Inputs are pinned (creative version, policy version, snapshot version, input hash), so a
    # later edit or a new policy makes the run stale instead of changing it. The app role may
    # insert runs but never update them.

    __tablename__ = "validation_runs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "policy_bundle_id"], ["policy_bundles.tenant_id", "policy_bundles.id"]
        ),
        # NULL (older runs, or retrieval unavailable) is not checked, as a composite key allows.
        ForeignKeyConstraint(
            ["tenant_id", "context_manifest_id"],
            ["context_manifests.tenant_id", "context_manifests.id"],
        ),
        # Image runs (NRC-8) pin the asset they checked; NULL for text runs.
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name="fk_validation_runs_asset_id_assets",
        ),
        Index("ix_validation_runs_tenant_id_asset_id", "tenant_id", "asset_id"),
        # An image or caption run of a validation-only creative (NRC-40) has a client creative
        # version instead; exactly one of the two is set.
        ForeignKeyConstraint(
            ["tenant_id", "client_creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
        ),
        ForeignKeyConstraint(
            ["client_creative_id", "client_creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        CheckConstraint(one_creative_check(CLIENT_RUN_KINDS), name="one_creative"),
        Index(
            "ix_validation_runs_tenant_id_client_creative",
            "tenant_id",
            "client_creative_id",
            "client_creative_version",
        ),
        # Latest run of one version and kind: the generation gate and the UI read it.
        Index(
            "ix_validation_runs_latest",
            "tenant_id",
            "creative_id",
            "creative_version",
            "input_kind",
            "created_at",
        ),
        # A later run may reuse this one's result only when its reuse_key is equal.
        Index(
            "ix_validation_runs_reuse",
            "tenant_id",
            "reuse_key",
            postgresql_where=text("reuse_key IS NOT NULL"),
        ),
        # Analytics (NRC-45) reads one tenant's runs over a created_at range.
        Index("ix_validation_runs_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    # NULL only for a validation-only creative's image or caption run (client_creative_* set).
    creative_id: Mapped[UUID | None]
    creative_version: Mapped[int | None]
    client_creative_id: Mapped[UUID | None]
    client_creative_version: Mapped[int | None]
    input_kind: Mapped[ValidationInputKind] = mapped_column(enum_column(ValidationInputKind))
    state: Mapped[ExecutionState] = mapped_column(enum_column(ExecutionState))
    outcome: Mapped[Outcome | None] = mapped_column(enum_column(Outcome))
    input_hash: Mapped[str] = mapped_column(String(64))
    # Image runs only (NRC-8): the asset and the exact stored version checked, and the OCR engine.
    asset_id: Mapped[UUID | None]
    asset_checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    asset_s3_version_id: Mapped[str | None] = mapped_column(String(1024))
    ocr_engine_version: Mapped[str | None] = mapped_column(String(64))
    policy_bundle_id: Mapped[UUID]
    policy_bundle_version: Mapped[int]
    study_snapshot_version: Mapped[int]
    # The policy context gathered for this run (NRC-5); the outcome comes from its rules.
    context_manifest_id: Mapped[UUID | None]
    # The manifest's content hash when the run used it, so later changes to its JSON show.
    context_manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    # The model that judged the semantic rules (e.g. simulator:judge-v1); NULL when no model ran.
    judge_model_id: Mapped[str | None] = mapped_column(String(100))
    judge_prompt_version: Mapped[str | None] = mapped_column(String(40))
    # Model calls made for this run; NULL when none.
    judge_attempts: Mapped[int | None]
    # Image runs only: the vision judge (judge_* above is the text judge). The model that
    # answered is recorded, which is the fallback when the configured one did not.
    vision_model_id: Mapped[str | None] = mapped_column(String(100))
    vision_prompt_version: Mapped[str | None] = mapped_column(String(40))
    vision_attempts: Mapped[int | None]
    # The run this one was copied from when an equal earlier result was reused; NULL when the
    # worker produced it.
    source_run_id: Mapped[UUID | None]
    # Version of the code checks and merge logic that produced the result.
    evaluation_version: Mapped[str | None] = mapped_column(String(40))
    # sha256 hex of the content and every dependency version; reuse only on an equal key.
    reuse_key: Mapped[str | None] = mapped_column(String(64))
    # gates, rule_results, findings and coverage_gaps; validated by the API schemas on read.
    result: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TextValidationSet(Base):
    # One click of "validate all text" (NRC-7): the validation run of each field that has text,
    # and the id of the job that suggests rewrites (id = that job's id). Insert-only.

    __tablename__ = "text_validation_sets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    creative_version: Mapped[int]
    # {input kind: validation run id} for the fields that had text. JSONB, so a new text field
    # (image text, F64) needs no column; validated by app.services.text_sets on read.
    field_runs: Mapped[dict[str, str]] = mapped_column(JSONB)
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TextSuggestion(Base):
    # The rewrite suggestions of a text set, stored once by the worker (id = the set's id).

    __tablename__ = "text_suggestions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "id"], ["text_validation_sets.tenant_id", "text_validation_sets.id"]
        ),
        # A later set may reuse this one's suggestions only when its reuse_key is equal.
        Index(
            "ix_text_suggestions_reuse",
            "tenant_id",
            "reuse_key",
            postgresql_where=text("reuse_key IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID]
    state: Mapped[SuggestionState] = mapped_column(enum_column(SuggestionState))
    # items and failure; validated by the API schemas on read.
    result: Mapped[dict[str, object]] = mapped_column(JSONB)
    model_id: Mapped[str | None] = mapped_column(String(100))
    prompt_version: Mapped[str | None] = mapped_column(String(40))
    attempts: Mapped[int | None]
    reuse_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VideoStageResult(Base):
    """The checkpoint of one media stage of a video validation (NRC-9). Insert-only.

    Reusable across jobs: the key is the video's bytes (sha256), the stage and the version of the
    tool that produced it, so a retry or a second job on the same file skips a finished stage
    and a new tool version never reuses an old result. Only the worker reads and writes it.
    output_key is the S3 key of a bulky output (the extracted audio, a keyframe set), never a URL.
    summary holds small facts only (frame times, durations; at most a few KB): the caller
    validates its shape and size before the insert, the database does not.
    """

    __tablename__ = "video_stage_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name="fk_video_stage_results_tenant_id_assets",
        ),
        Index("ix_video_stage_results_tenant_id_asset_id", "tenant_id", "asset_id"),
        # Two jobs on the same bytes share one checkpoint.
        UniqueConstraint(
            "tenant_id",
            "asset_checksum_sha256",
            "stage",
            "tool_version",
            name="uq_video_stage_results_checkpoint",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    asset_id: Mapped[UUID]
    asset_checksum_sha256: Mapped[str] = mapped_column(String(64))
    stage: Mapped[VideoStage] = mapped_column(enum_column(VideoStage))
    # The tool and its version (an ffprobe or ffmpeg build, a model id) that produced the result.
    tool_version: Mapped[str] = mapped_column(String(64))
    output_key: Mapped[str | None] = mapped_column(String(1024))
    summary: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ValidationSpend(Base):
    """One paid call of a validation job (NRC-26 spend caps): a model call or an OCR page.

    The worker inserts the row before the call, reserved at its worst case, under a per-tenant
    lock and only if it fits the daily budget and the job's per-check cap
    (app.services.validation_spend); after the call it settles the row at the billed cost, or
    releases it to zero when nothing was billed. The API reads the last 24 hours for the daily
    budget. Nobody deletes a row. No row for simulated calls.
    """

    __tablename__ = "validation_spend"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
        CheckConstraint("cost_usd_micros >= 0", name="cost_not_negative"),
        CheckConstraint("estimate_usd_micros >= 0", name="estimate_not_negative"),
        CheckConstraint(
            "state <> 'released' OR cost_usd_micros = 0", name="released_costs_nothing"
        ),
        Index("ix_validation_spend_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_validation_spend_tenant_id_job_id", "tenant_id", "job_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    job_id: Mapped[UUID]
    purpose: Mapped[ValidationSpendPurpose] = mapped_column(enum_column(ValidationSpendPurpose))
    # The Bedrock model id, or "textract" for an OCR page.
    model_id: Mapped[str] = mapped_column(String(100))
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    pages: Mapped[int | None]
    # The worst case reserved before the call, and what the row counts against the budget: the
    # worst case while reserved; once settled, the cost from the reported usage (or the worst
    # case when the provider reported none, usage_reported false); zero once released.
    estimate_usd_micros: Mapped[int] = mapped_column(BigInteger)
    cost_usd_micros: Mapped[int] = mapped_column(BigInteger)
    usage_reported: Mapped[bool]
    state: Mapped[ValidationSpendState] = mapped_column(enum_column(ValidationSpendState))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
