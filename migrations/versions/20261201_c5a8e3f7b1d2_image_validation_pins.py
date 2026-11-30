"""Image validation pins (NRC-8).

An image validation job and its run record the exact asset version they check: the asset, its
sha256, its S3 version id, and the OCR engine version. jobs and validation_runs get four nullable
columns each and a composite foreign key from (tenant_id, asset_id) to assets. Expand-only: new
nullable columns, no backfill needed (every existing job and run is a text run and keeps NULL),
nothing dropped or renamed. Grants are table-level and unchanged: validation_runs stays
insert-only and the API role already inserts jobs.

Revision ID: c5a8e3f7b1d2
Revises: 9b2e6d4f1a57
Create Date: 2026-12-01 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5a8e3f7b1d2"
down_revision: str | None = "9b2e6d4f1a57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("jobs", "validation_runs")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("asset_id", sa.Uuid(), nullable=True))
        op.add_column(table, sa.Column("asset_checksum_sha256", sa.String(64), nullable=True))
        op.add_column(table, sa.Column("asset_s3_version_id", sa.String(1024), nullable=True))
        op.add_column(table, sa.Column("ocr_engine_version", sa.String(64), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_{table}_asset_id_assets"),
            table,
            "assets",
            ["tenant_id", "asset_id"],
            ["tenant_id", "id"],
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_constraint(op.f(f"fk_{table}_asset_id_assets"), table, type_="foreignkey")
        op.drop_column(table, "ocr_engine_version")
        op.drop_column(table, "asset_s3_version_id")
        op.drop_column(table, "asset_checksum_sha256")
        op.drop_column(table, "asset_id")
