"""Ordered images of a creative version: carousels and multi-photo posts (NRC-32).

- creative_media_items: the images of one creative version in the order they are shown, one row
  per image. Insert only: every change of the list (reorder, add, remove) is a new revision of
  the whole list, and the highest revision is the list now. A version with no rows is a
  single-image post, as before. The approval manifest lists these images in order, so an
  approval goes stale when the list changes. marketing_app SELECT, INSERT; marketing_worker
  SELECT (the dispatch guard rebuilds the manifest).

Same tenant pattern as the other tables: RLS ENABLE + FORCE with the tenant_isolation policy.
The new table is empty, so nothing is rewritten.

BEFORE MERGE: down_revision points at 3d8bbc19d42b (NRC-68's publication batches, the head of
the branch this one is stacked on). Re-point it to the end of the release chain when rebasing,
so there is a single head.

Revision ID: 768b63092bd8
Revises: 3d8bbc19d42b
Create Date: 2026-12-10 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "768b63092bd8"
down_revision: str | None = "3d8bbc19d42b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "creative_media_items"
# Upper bound of any network's multi-image post; the capability registry sets the real one.
MAX_POSITION = 19


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"position BETWEEN 0 AND {MAX_POSITION}",
            name=op.f("ck_creative_media_items_position_in_range"),
        ),
        sa.CheckConstraint("revision >= 1", name=op.f("ck_creative_media_items_revision_positive")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["creatives.tenant_id", "creatives.id"],
            name=op.f("fk_creative_media_items_tenant_id_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
            name=op.f("fk_creative_media_items_creative_id_creative_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name=op.f("fk_creative_media_items_tenant_id_assets"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "creative_id",
            "creative_version",
            "revision",
            "position",
            name=op.f("pk_creative_media_items"),
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "creative_id",
            "creative_version",
            "revision",
            "asset_id",
            name=op.f("uq_creative_media_items_revision_asset"),
        ),
    )
    # Names are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Drops every image list: those versions read as single-image posts again, and approvals
    # recorded for a list go stale (their manifest names images the version no longer lists).
    op.drop_table(TABLE)
