"""Record what a video generation job was accepted for (NRC-10).

jobs.duration_seconds, audio and aspect_ratio are set when a video job is accepted and never
change, so a resend with the same idempotency key builds the identical request. They are NULL for
every existing job and for image jobs.

Expand-only: three nullable columns and a check on a table the roles already have table-level
grants on, so no grant changes.

Revision ID: e8a1c47b3d62
Revises: 4c8e1a7d9b36
Create Date: 2026-12-09 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a1c47b3d62"
down_revision: str | None = "4c8e1a7d9b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("duration_seconds", sa.SmallInteger(), nullable=True))
    op.add_column("jobs", sa.Column("audio", sa.Boolean(), nullable=True))
    op.add_column("jobs", sa.Column("aspect_ratio", sa.String(length=8), nullable=True))
    op.create_check_constraint(
        "duration_seconds_positive",
        "jobs",
        "duration_seconds IS NULL OR duration_seconds > 0",
    )


def downgrade() -> None:
    op.drop_constraint("duration_seconds_positive", "jobs", type_="check")
    op.drop_column("jobs", "aspect_ratio")
    op.drop_column("jobs", "audio")
    op.drop_column("jobs", "duration_seconds")
