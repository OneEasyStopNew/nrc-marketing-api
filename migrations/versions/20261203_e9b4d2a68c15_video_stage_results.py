"""Video stage results (NRC-9): the reusable checkpoint of one media stage of a video validation.

One row per (tenant, video bytes, stage, tool version), so a retry or a second job on the same file
skips a finished stage and a new tool version never reuses an old result. Only the worker uses it:
it gets SELECT and INSERT (rows are never changed), the API role gets nothing. The composite
foreign key to assets is added NOT VALID and validated in a second statement, as for the image
pins. Expand-only: a new table, nothing existing changes.

Revision ID: e9b4d2a68c15
Revises: d8a41f6c2b37
Create Date: 2026-12-03 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e9b4d2a68c15"
down_revision: str | None = "d8a41f6c2b37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "video_stage_results"
FK = "fk_video_stage_results_tenant_id_assets"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("asset_checksum_sha256", sa.String(length=64), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("tool_version", sa.String(length=64), nullable=False),
        sa.Column("output_key", sa.String(length=1024), nullable=True),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_video_stage_results")),
        sa.UniqueConstraint(
            "tenant_id",
            "asset_checksum_sha256",
            "stage",
            "tool_version",
            name="uq_video_stage_results_checkpoint",
        ),
    )
    # The table is new and empty, so the plain add is cheap; the two statements keep the pattern.
    op.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {FK} FOREIGN KEY (tenant_id, asset_id) "
        "REFERENCES assets (tenant_id, id) NOT VALID"
    )
    op.execute(f"ALTER TABLE {TABLE} VALIDATE CONSTRAINT {FK}")
    op.create_index(op.f(f"ix_{TABLE}_tenant_id_asset_id"), TABLE, ["tenant_id", "asset_id"])
    # Table, role and privileges are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Dropping a table also drops its policy, indexes and grants.
    op.drop_table(TABLE)
