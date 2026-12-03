"""Image validation pins (NRC-8).

An image validation job and its run record the exact asset version they check: the asset, its
sha256, its S3 version id, and the OCR engine version. jobs and validation_runs get four nullable
columns each, a composite foreign key from (tenant_id, asset_id) to assets (added NOT VALID, then
validated in a second statement, so the add does not scan the table under a lock) and an index on
(tenant_id, asset_id). validation_runs also records the vision judge's model, prompt version and
call count, and the run a reused result was copied from. Expand-only: new nullable columns, no
backfill needed (every existing job and run is a text run and keeps NULL), nothing dropped or
renamed. Grants are table-level and unchanged: validation_runs stays insert-only and the API role
already inserts jobs. The indexes are built plainly: no production data exists yet.

Revision ID: c5a8e3f7b1d2
Revises: a7c41e5b9d30
Create Date: 2026-12-01 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5a8e3f7b1d2"
down_revision: str | None = "a7c41e5b9d30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("jobs", "validation_runs")


RUN_COLUMNS = (
    ("vision_model_id", sa.String(100)),
    ("vision_prompt_version", sa.String(40)),
    ("vision_attempts", sa.Integer()),
    ("source_run_id", sa.Uuid()),
)


def _fk(table: str) -> str:
    return f"fk_{table}_asset_id_assets"


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("asset_id", sa.Uuid(), nullable=True))
        op.add_column(table, sa.Column("asset_checksum_sha256", sa.String(64), nullable=True))
        op.add_column(table, sa.Column("asset_s3_version_id", sa.String(1024), nullable=True))
        op.add_column(table, sa.Column("ocr_engine_version", sa.String(64), nullable=True))
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {_fk(table)} FOREIGN KEY (tenant_id, asset_id) "
            "REFERENCES assets (tenant_id, id) NOT VALID"
        )
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {_fk(table)}")
        op.create_index(op.f(f"ix_{table}_tenant_id_asset_id"), table, ["tenant_id", "asset_id"])
    for name, column_type in RUN_COLUMNS:
        op.add_column("validation_runs", sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(RUN_COLUMNS):
        op.drop_column("validation_runs", name)
    for table in TABLES:
        op.drop_index(op.f(f"ix_{table}_tenant_id_asset_id"), table_name=table)
        op.drop_constraint(_fk(table), table, type_="foreignkey")
        op.drop_column(table, "ocr_engine_version")
        op.drop_column(table, "asset_s3_version_id")
        op.drop_column(table, "asset_checksum_sha256")
        op.drop_column(table, "asset_id")
