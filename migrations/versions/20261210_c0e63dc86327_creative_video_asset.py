"""The uploaded video of a video creative version (NRC-9).

Nullable: image versions and existing versions have none. A composite foreign key to assets
(tenant_id, id) keeps the video in the version's tenant; rows with no video are not checked. The
column is new and empty, so adding the key scans nothing. The app role's table-level SELECT and
INSERT grants on creative_versions cover the column; it still cannot UPDATE it.
Downgrade drops the key and the column, and with them every version's video reference.

Revision ID: c0e63dc86327
Revises: 0ac5b617e07b
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0e63dc86327"
down_revision: str | None = "0ac5b617e07b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "creative_versions"
FOREIGN_KEY = "fk_creative_versions_tenant_id_assets"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("video_asset_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f(FOREIGN_KEY), TABLE, "assets", ["tenant_id", "video_asset_id"], ["tenant_id", "id"]
    )


def downgrade() -> None:
    op.drop_constraint(op.f(FOREIGN_KEY), TABLE, type_="foreignkey")
    op.drop_column(TABLE, "video_asset_id")
