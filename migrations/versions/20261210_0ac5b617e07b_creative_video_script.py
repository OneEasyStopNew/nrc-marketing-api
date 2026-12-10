"""The script of a video creative version: the words to say and show (NRC-9).

Nullable: image versions and existing versions have none. The app role's table-level SELECT and
INSERT grants on creative_versions cover the new column; it still cannot UPDATE it.
Downgrade drops the column and every version's video script (see docs/migrations.md).

Revision ID: 0ac5b617e07b
Revises: e9b4d2a68c15
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0ac5b617e07b"
down_revision: str | None = "e9b4d2a68c15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "creative_versions"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("video_script", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column(TABLE, "video_script")
