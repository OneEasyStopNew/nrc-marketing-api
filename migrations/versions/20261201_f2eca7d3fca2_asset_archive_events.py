"""Media library archive (NRC-3): asset_archive_events.

Removing a file from the media library is a soft delete. Each archive or restore adds one row;
an asset's current state is its latest row. assets stays unchanged (insert-only), and no bytes
are deleted, so records that point at the file keep working.

Insert-only: marketing_app gets SELECT and INSERT, never UPDATE or DELETE, so the history can't
be rewritten. marketing_worker gets nothing: no worker reads it (the cleanup job keeps archived
files because they are assets).

Revision ID: f2eca7d3fca2
Revises: c4e7a2b9d150
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2eca7d3fca2"
down_revision: str | None = "9b2e6d4f1a57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
TABLE = "asset_archive_events"
INDEX = "ix_asset_archive_events_tenant_id_asset_id_created_at"
# Unset or reset settings read as '' after a transaction ends; NULLIF makes that match nothing.
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
ARCHIVE_ACTIONS = ("archived", "restored")


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column(
            "action",
            sa.Enum(*ARCHIVE_ACTIONS, name="archiveaction", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "action IN ('archived', 'restored')",
            name=op.f("ck_asset_archive_events_known_action"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name=op.f("fk_asset_archive_events_tenant_id_assets"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_asset_archive_events")),
    )
    op.create_index(
        INDEX, TABLE, ["tenant_id", "asset_id", sa.text("created_at DESC")], unique=False
    )

    # Table names and privileges are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    # Dropping the table also drops its policy and grants.
    op.drop_table(TABLE)
