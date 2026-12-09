"""Image provider balance entries recorded by an administrator (NRC-62, NRC-42).

One tenant table with the usual RLS (ENABLE + FORCE, tenant_isolation on app.tenant_id). The
provider has no balance or top-up API, so an administrator records the figure its console shows
(SNAPSHOT) and any funds added later (TOP_UP); GET /usage/balance subtracts the generations the
module recorded since.

Grants: marketing_app reads and adds rows (insert-only: no UPDATE, no DELETE, so a figure is
never rewritten). marketing_worker gets nothing; generation never reads it.

Revision ID: 8985eefe38a6
Revises: 057e0b4c6512
Create Date: 2026-12-09 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8985eefe38a6"
down_revision: str | None = "057e0b4c6512"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "provider_balance_entries"
KINDS = ("SNAPSHOT", "TOP_UP")


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(*KINDS, name="balanceentrykind", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("amount_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("recorded_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "amount_usd_micros >= 0", name="ck_provider_balance_entries_amount_not_negative"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_provider_balance_entries_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_provider_balance_entries"),
    )
    op.create_index("ix_provider_balance_entries_latest", TABLE, ["tenant_id", "provider", "as_of"])
    # Table and role names are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")


def downgrade() -> None:
    # Destroys the recorded figures; the balance shows as unavailable until a new snapshot.
    op.drop_index("ix_provider_balance_entries_latest", table_name=TABLE)
    op.drop_table(TABLE)
