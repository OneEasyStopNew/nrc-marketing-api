"""Ordered media items of a publication and the provider ids of each item (NRC-32).

- publication_items: the approved media of a carousel or multi-photo post, in the approved order
  (position 0 is the first item and also publications.asset_id). Written once with the
  publication and never changed: marketing_app SELECT, INSERT; marketing_worker SELECT (the
  dispatch checks re-read every item). Single-media publications keep only publications.asset_id.
- publication_attempts.provider_child_ids: the provider id of each item, in order (Instagram
  carousel item containers, Facebook unpublished photo ids). Each id is committed before the
  next provider call, so a restart resumes with the recorded items. The existing table grants
  and RLS cover the new column.

Same tenant pattern as the other tables: RLS ENABLE + FORCE with the tenant_isolation policy.
The new table is empty and the column is nullable without a default, so nothing is rewritten.

Revision ID: 46b9077ad6c3
Revises: abf5b951f8f1
Create Date: 2026-12-02 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "46b9077ad6c3"
down_revision: str | None = "abf5b951f8f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "publication_items"
ATTEMPTS = "publication_attempts"
# Upper bound of any network's carousel (Instagram allows 20); the registry sets the real one.
MAX_POSITION = 19


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"position BETWEEN 0 AND {MAX_POSITION}",
            name=op.f("ck_publication_items_position_in_range"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["publications.tenant_id", "publications.id"],
            name=op.f("fk_publication_items_tenant_id_publications"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name=op.f("fk_publication_items_tenant_id_assets"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "publication_id", "position", name=op.f("pk_publication_items")
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "publication_id",
            "asset_id",
            name=op.f("uq_publication_items_tenant_id_publication_id_asset_id"),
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
    op.add_column(
        ATTEMPTS,
        sa.Column("provider_child_ids", postgresql.ARRAY(sa.String(length=128)), nullable=True),
    )


def downgrade() -> None:
    # Drops the item lists of carousels and multi-photo posts and their recorded provider ids;
    # posts already live on Facebook or Instagram stay live.
    op.drop_column(ATTEMPTS, "provider_child_ids")
    op.drop_table(TABLE)
