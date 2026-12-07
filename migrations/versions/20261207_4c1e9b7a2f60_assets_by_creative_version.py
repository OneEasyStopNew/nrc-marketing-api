"""Index assets by creative version (NRC-2).

The creative detail, its version history (which now returns each version's asset_id), the drafts
list and the approval gate all look up the newest image of a creative version. assets had no
index for that, so each lookup scanned the table.

Built CONCURRENTLY outside the migration transaction so inserts of new images are not blocked
while it builds. No new table or column, so no RLS or grant changes.

Revision ID: 4c1e9b7a2f60
Revises: 044192598ab8
Create Date: 2026-12-07 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4c1e9b7a2f60"
down_revision: str | None = "044192598ab8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_assets_tenant_id_creative_id_creative_version"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX,
            "assets",
            ["tenant_id", "creative_id", "creative_version", "created_at"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(INDEX, table_name="assets", postgresql_concurrently=True, if_exists=True)
