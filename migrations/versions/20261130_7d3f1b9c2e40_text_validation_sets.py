"""One-click text validation (NRC-7): text sets and their rewrite suggestions.

text_validation_sets holds one click of "validate all text": the validation run of each field
that had text. The API inserts it; the worker reads it. text_suggestions holds the rewrites the
model proposed for the set, stored once by the worker. Both are insert-only (nobody gets UPDATE)
and force row-level security with the tenant_isolation policy. Expand-only: new tables only.

Revision ID: 7d3f1b9c2e40
Revises: c4e81d27a9b3
Create Date: 2026-11-30 13:25:47.349093
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7d3f1b9c2e40"
down_revision: str | None = "c4e81d27a9b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = ("text_validation_sets", "text_suggestions")
# Each role gets only what its code uses: the API inserts sets and reads suggestions; the worker
# reads sets and inserts suggestions.
GRANTS = {
    APP_ROLE: {"text_validation_sets": "SELECT, INSERT", "text_suggestions": "SELECT"},
    WORKER_ROLE: {"text_validation_sets": "SELECT", "text_suggestions": "SELECT, INSERT"},
}


def upgrade() -> None:
    op.create_table(
        "text_validation_sets",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("field_runs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["creatives.tenant_id", "creatives.id"],
            name=op.f("fk_text_validation_sets_tenant_id_creatives"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_text_validation_sets")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_text_validation_sets_tenant_id_id")),
    )
    op.create_table(
        "text_suggestions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("model_id", sa.String(length=100), nullable=True),
        sa.Column("prompt_version", sa.String(length=40), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=True),
        sa.Column("reuse_key", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "id"],
            ["text_validation_sets.tenant_id", "text_validation_sets.id"],
            name=op.f("fk_text_suggestions_tenant_id_text_validation_sets"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_text_suggestions")),
    )
    op.create_index(
        "ix_text_suggestions_reuse",
        "text_suggestions",
        ["tenant_id", "reuse_key"],
        postgresql_where=sa.text("reuse_key IS NOT NULL"),
    )
    # Table names, roles and privileges are the constants above, never user input.
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
    for role, grants in GRANTS.items():
        for table, privileges in grants.items():
            op.execute(f"GRANT {privileges} ON {table} TO {role}")


def downgrade() -> None:
    # Dropping a table also drops its policies and grants.
    op.drop_index(
        "ix_text_suggestions_reuse",
        table_name="text_suggestions",
        postgresql_where=sa.text("reuse_key IS NOT NULL"),
    )
    op.drop_table("text_suggestions")
    op.drop_table("text_validation_sets")
