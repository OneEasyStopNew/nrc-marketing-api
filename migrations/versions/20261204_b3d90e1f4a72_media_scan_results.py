"""Malware scan results (NRC-3): what GuardDuty reported for each uploaded object version.

media_scan_results: one row per (bucket, key, version id), written by the media worker from the
scan-result events on the media queue and read by the GuardDuty scanner. An event carries no
tenant, so the table is not tenant data and has no RLS. marketing_worker may read and insert rows
and may change the status and report time of a row; it may not delete. marketing_app gets
nothing.

Revision ID: b3d90e1f4a72
Revises: 9b3e5d71c2a4
Create Date: 2026-12-04 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3d90e1f4a72"
down_revision: str | None = "9b3e5d71c2a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
TABLE = "media_scan_results"
STATUSES = ("NO_THREATS_FOUND", "THREATS_FOUND", "UNSUPPORTED", "ACCESS_DENIED", "FAILED")


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("bucket", sa.String(length=63), nullable=False),
        sa.Column("s3_key", sa.String(length=1024), nullable=False),
        sa.Column("s3_version_id", sa.String(length=1024), nullable=False),
        sa.Column(
            "status",
            sa.Enum(*STATUSES, name="scanresultstatus", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "bucket", "s3_key", "s3_version_id", name=op.f("pk_media_scan_results")
        ),
    )
    # Table and role names are the constants above, never user input.
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {WORKER_ROLE}")
    op.execute(f"GRANT UPDATE (status, reported_at) ON {TABLE} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.drop_table(TABLE)
