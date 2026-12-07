"""Instagram container tracking on publication attempts (NRC-15).

Two nullable columns on publication_attempts:
- provider_container_id: the Instagram media container, committed before it is polled or
  published, so a restarted worker resumes with it and a lost media_publish answer is looked up
  by it instead of being sent again.
- publish_requested_at: committed right before media_publish. Set means the post may be live.

No new table, policy or grant: RLS and the existing table grants (marketing_app SELECT, INSERT,
UPDATE; marketing_worker SELECT, UPDATE) cover new columns. Adding nullable columns without a
default is a catalog-only change, so nothing is rewritten or locked for long.

Revision ID: 061e11e0fa9d
Revises: c52d8a7e9f14
Create Date: 2026-12-01 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "061e11e0fa9d"
down_revision: str | None = "c52d8a7e9f14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "publication_attempts"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("provider_container_id", sa.String(length=128), nullable=True))
    op.add_column(
        TABLE, sa.Column("publish_requested_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    # Drops the container ids of Instagram attempts; posts already live on Instagram stay live.
    op.drop_column(TABLE, "publish_requested_at")
    op.drop_column(TABLE, "provider_container_id")
