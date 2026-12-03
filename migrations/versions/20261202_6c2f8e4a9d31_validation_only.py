"""Validation-only creatives (NRC-40): client content checked without any generation.

New tables, all tenant data with RLS ENABLE + FORCE and the tenant_isolation policy:

- client_creatives: header of a validation-only creative (origin CLIENT_UPLOAD, workflow_mode
  VALIDATION_ONLY, both CHECK-constrained). The app may move current_version only.
- client_creative_versions / client_creative_media: immutable versions and their uploaded
  media in carousel order, each item pinned by asset id, S3 version id and checksum. The app
  may insert and read, never update or delete.
- validation_reports: one combined check of one version, pinned to its content hash and its
  media pins. The app may finish a running report and mark it invalidated; nothing else
  changes.
- correction_proposals: NRC-11 proposals (a media target pins its item) and the person's
  accept/reject decision.
- usage_events: insert-only usage log by category (validation, correction, generation).
- client_creative_replays: insert-only, the response each idempotent command committed, so a
  retry with the same key gets exactly that response back.

No grants to marketing_worker: nothing here runs in the worker yet.

Revision ID: 6c2f8e4a9d31
Revises: c4e7a2b9d150
Create Date: 2026-12-02 16:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "6c2f8e4a9d31"
down_revision: str | None = "c4e7a2b9d150"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
# Unset or reset settings read as '' after a transaction ends; NULLIF makes that match nothing.
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
# Least privilege for the API role, per table. Table and column names are constants, never input.
GRANTS: dict[str, str] = {
    "client_creatives": "SELECT, INSERT, UPDATE (current_version, updated_at)",
    "client_creative_versions": "SELECT, INSERT",
    "client_creative_media": "SELECT, INSERT",
    "validation_reports": (
        "SELECT, INSERT, UPDATE (state, outcome, ready_for_approval, components, blockers,"
        " completed_at, invalidated_at, invalidation_reason)"
    ),
    "correction_proposals": (
        "SELECT, INSERT, UPDATE (status, decided_by, decided_at, decision_note, result_version)"
    ),
    "usage_events": "SELECT, INSERT",
    "client_creative_replays": "SELECT, INSERT",
}


def upgrade() -> None:
    op.create_table(
        "client_creatives",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("study_id", sa.Uuid(), nullable=False),
        sa.Column(
            "origin",
            sa.Enum("CLIENT_UPLOAD", name="creativeorigin", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column(
            "workflow_mode",
            sa.Enum("VALIDATION_ONLY", name="workflowmode", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("current_version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "origin = 'CLIENT_UPLOAD'", name=op.f("ck_client_creatives_origin_is_client_upload")
        ),
        sa.CheckConstraint(
            "workflow_mode = 'VALIDATION_ONLY'",
            name=op.f("ck_client_creatives_mode_is_validation_only"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "study_id"],
            ["studies.tenant_id", "studies.id"],
            name=op.f("fk_client_creatives_tenant_id_studies"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_creatives")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_client_creatives_tenant_id_id")),
    )
    op.create_index(
        "ix_client_creatives_tenant_id_created_at",
        "client_creatives",
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "client_creative_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "origin",
            sa.Enum("CLIENT_UPLOAD", name="creativeorigin", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column(
            "workflow_mode",
            sa.Enum("VALIDATION_ONLY", name="workflowmode", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column(
            "change",
            sa.Enum(
                "INITIAL",
                "CORRECTION_ACCEPTED",
                "MANUAL_REPLACEMENT",
                name="versionchange",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("parent_version", sa.Integer(), nullable=True),
        sa.Column("correction_proposal_id", sa.Uuid(), nullable=True),
        sa.Column("caption", sa.Text(), nullable=True),
        sa.Column(
            "language", sa.Enum("en", name="language", native_enum=False, length=32), nullable=False
        ),
        sa.Column(
            "channel",
            sa.Enum("facebook", name="channel", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column(
            "post_format",
            sa.Enum("feed_image", name="postformat", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("study_snapshot_id", sa.Uuid(), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(change = 'INITIAL' AND parent_version IS NULL AND version = 1)"
            " OR (change <> 'INITIAL' AND parent_version IS NOT NULL"
            " AND parent_version < version)",
            name=op.f("ck_client_creative_versions_lineage_matches_change"),
        ),
        sa.CheckConstraint(
            "origin = 'CLIENT_UPLOAD'",
            name=op.f("ck_client_creative_versions_origin_is_client_upload"),
        ),
        sa.CheckConstraint(
            "workflow_mode = 'VALIDATION_ONLY'",
            name=op.f("ck_client_creative_versions_mode_is_validation_only"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
            name=op.f("fk_client_creative_versions_tenant_id_client_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "study_snapshot_id"],
            ["study_snapshots.tenant_id", "study_snapshots.id"],
            name=op.f("fk_client_creative_versions_tenant_id_study_snapshots"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_creative_versions")),
        sa.UniqueConstraint(
            "creative_id", "version", name=op.f("uq_client_creative_versions_creative_id_version")
        ),
        sa.UniqueConstraint(
            "tenant_id", "id", name=op.f("uq_client_creative_versions_tenant_id_id")
        ),
    )
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "category",
            sa.Enum(
                "validation",
                "correction",
                "generation",
                name="usagecategory",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.Column("cost_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=True),
        sa.Column("reference_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
            name=op.f("fk_usage_events_tenant_id_client_creatives"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_events")),
    )
    op.create_index(
        "ix_usage_events_tenant_id_category",
        "usage_events",
        ["tenant_id", "category", "created_at"],
        unique=False,
    )
    op.create_table(
        "validation_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "QUEUED",
                "RUNNING",
                "WAITING_PROVIDER",
                "NEEDS_REVIEW",
                "SUCCEEDED",
                "FAILED",
                "CANCEL_REQUESTED",
                "CANCELLED",
                "UNKNOWN",
                name="executionstate",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "outcome",
            sa.Enum("PASS", "FAIL", "NEEDS_REVIEW", name="outcome", native_enum=False, length=32),
            nullable=True,
        ),
        sa.Column("ready_for_approval", sa.Boolean(), nullable=False),
        sa.Column("policy_bundle_id", sa.Uuid(), nullable=True),
        sa.Column("policy_bundle_version", sa.Integer(), nullable=True),
        sa.Column("study_snapshot_version", sa.Integer(), nullable=True),
        sa.Column("media", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("components", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("blockers", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invalidation_reason", sa.String(length=500), nullable=True),
        sa.ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
            name=op.f("fk_validation_reports_creative_id_client_creative_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
            name=op.f("fk_validation_reports_tenant_id_client_creatives"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_validation_reports")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_validation_reports_tenant_id_id")),
    )
    op.create_index(
        "ix_validation_reports_latest",
        "validation_reports",
        ["tenant_id", "creative_id", "creative_version", "created_at"],
        unique=False,
    )
    op.create_table(
        "correction_proposals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column(
            "target",
            sa.Enum(
                "caption",
                "image_overlay",
                "video_subtitle",
                "image_repair",
                "video_repair",
                name="proposaltarget",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("media_position", sa.Integer(), nullable=True),
        sa.Column("media_asset_id", sa.Uuid(), nullable=True),
        sa.Column("media_s3_version_id", sa.String(length=1024), nullable=True),
        sa.Column("media_checksum_sha256", sa.String(length=64), nullable=True),
        sa.Column("rule_id", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("original_text", sa.Text(), nullable=True),
        sa.Column("proposed_text", sa.Text(), nullable=True),
        sa.Column("automated_edit_supported", sa.Boolean(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "PROPOSED",
                "ACCEPTED",
                "REJECTED",
                "SUPERSEDED",
                name="proposalstatus",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("decided_by", sa.String(length=128), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(length=500), nullable=True),
        sa.Column("result_version", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["creative_id", "base_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
            name=op.f("fk_correction_proposals_creative_id_client_creative_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
            name=op.f("fk_correction_proposals_tenant_id_client_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "report_id"],
            ["validation_reports.tenant_id", "validation_reports.id"],
            name=op.f("fk_correction_proposals_tenant_id_validation_reports"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_correction_proposals")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_correction_proposals_tenant_id_id")),
    )
    op.create_index(
        "ix_correction_proposals_creative",
        "correction_proposals",
        ["tenant_id", "creative_id", "base_version"],
        unique=False,
    )
    op.create_table(
        "client_creative_media",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum("image", "video", name="mediakind", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("s3_version_id", sa.String(length=1024), nullable=True),
        sa.Column("checksum_sha256", sa.String(length=64), nullable=False),
        sa.CheckConstraint(
            "position >= 0", name=op.f("ck_client_creative_media_position_not_negative")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name=op.f("fk_client_creative_media_tenant_id_assets"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["client_creative_versions.tenant_id", "client_creative_versions.id"],
            name=op.f("fk_client_creative_media_tenant_id_client_creative_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_client_creative_media")),
        sa.UniqueConstraint(
            "version_id", "position", name=op.f("uq_client_creative_media_version_id_position")
        ),
    )

    op.create_table(
        "client_creative_replays",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("route", sa.String(length=100), nullable=False),
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("response", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "route", "key"],
            [
                "idempotency_records.tenant_id",
                "idempotency_records.route",
                "idempotency_records.key",
            ],
            name=op.f("fk_client_creative_replays_tenant_id_idempotency_records"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "route", "key", name=op.f("pk_client_creative_replays")
        ),
    )

    for table, privileges in GRANTS.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT {privileges} ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    # Dropping a table also drops its policy and grants.
    op.drop_table("client_creative_replays")
    op.drop_table("client_creative_media")
    op.drop_index("ix_correction_proposals_creative", table_name="correction_proposals")
    op.drop_table("correction_proposals")
    op.drop_index("ix_validation_reports_latest", table_name="validation_reports")
    op.drop_table("validation_reports")
    op.drop_index("ix_usage_events_tenant_id_category", table_name="usage_events")
    op.drop_table("usage_events")
    op.drop_table("client_creative_versions")
    op.drop_index("ix_client_creatives_tenant_id_created_at", table_name="client_creatives")
    op.drop_table("client_creatives")
