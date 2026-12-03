"""Human approvals (NRC-12): decisions bound to a manifest hash, and why approvals went stale.

approvals holds one row per reviewer decision (approve, reject, request changes) on an exact
creative version, with the canonical manifest the reviewer saw, its SHA-256, the approver, the
permission rules applied and, for an approval, its expiry. sequence numbers the decisions on one
creative; the unique key turns two concurrent decisions into one success and one conflict.

approval_invalidations records why an approval went stale (content, asset, validation, policy,
study, media authorization, expiry, superseded), at most one row per reason, so the edit, the
next decision, the reconcile script and the dispatch guard can all record the same finding.

Both tables are insert-only for the API role (SELECT, INSERT) and forced under row-level
security like every tenant table. The worker gets nothing: approvals are decided in the API.

Revision ID: e3b9c41d7a52
Revises: fcb0f851d9f2
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e3b9c41d7a52"
down_revision: str | None = "fcb0f851d9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
APPROVALS = "approvals"
INVALIDATIONS = "approval_invalidations"
# Unset or reset settings read as '' after a transaction ends; NULLIF makes that match nothing.
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
DECISIONS = ("APPROVE", "REJECT", "REQUEST_CHANGES")
STALE_REASONS = (
    "CONTENT_CHANGED",
    "ASSET_CHANGED",
    "VALIDATION_CHANGED",
    "POLICY_CHANGED",
    "STUDY_CHANGED",
    "STUDY_CLOSED",
    "MEDIA_AUTHORIZATION_EXPIRED",
    "EXPIRED",
    "SUPERSEDED",
)
SOURCES = ("edit", "decision", "reconcile", "dispatch")
FIELDS_MATCH_DECISION = (
    "(decision = 'APPROVE') = (expires_at IS NOT NULL)"
    " AND (decision = 'APPROVE' OR adjudications = '[]'::jsonb)"
)


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _created_now(name: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        APPROVALS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("decision", _enum("approvaldecision", *DECISIONS), nullable=False),
        sa.Column("manifest", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("manifest_schema", sa.String(length=32), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("approver_sub", sa.String(length=128), nullable=False),
        sa.Column("approver_roles", sa.ARRAY(sa.String(length=32)), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("adjudications", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("permission_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        _created_now("created_at"),
        sa.CheckConstraint("sequence >= 1", name=op.f("ck_approvals_sequence_positive")),
        sa.CheckConstraint(
            FIELDS_MATCH_DECISION, name=op.f("ck_approvals_approval_fields_match_decision")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["creatives.tenant_id", "creatives.id"],
            name=op.f("fk_approvals_tenant_id_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
            name=op.f("fk_approvals_creative_id_creative_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approvals")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_approvals_tenant_id_id")),
        sa.UniqueConstraint(
            "tenant_id",
            "creative_id",
            "sequence",
            name=op.f("uq_approvals_tenant_id_creative_id_sequence"),
        ),
    )
    op.create_table(
        INVALIDATIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("reason", _enum("stalereason", *STALE_REASONS), nullable=False),
        sa.Column("details", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source", _enum("invalidationsource", *SOURCES), nullable=False),
        _created_now("detected_at"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "approval_id"],
            ["approvals.tenant_id", "approvals.id"],
            name=op.f("fk_approval_invalidations_tenant_id_approvals"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval_invalidations")),
        sa.UniqueConstraint(
            "tenant_id",
            "approval_id",
            "reason",
            name=op.f("uq_approval_invalidations_tenant_id_approval_id_reason"),
        ),
    )

    # Table names and the role are the constants above, never user input.
    for table in (APPROVALS, INVALIDATIONS):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT SELECT, INSERT ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    # Dropping a table also drops its policy and grants. Local development only: it deletes
    # the approval history.
    op.drop_table(INVALIDATIONS)
    op.drop_table(APPROVALS)
