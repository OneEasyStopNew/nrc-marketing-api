"""One-person mode per tenant (NRC-65).

tenants.one_person_mode lets one login that holds every capability approve its own post, run
its own ads and approve and activate its own rule bundle. Off for every tenant (the default);
an operator turns it on with scripts/set_one_person_mode.py, which also records who changed it
and when (one_person_mode_changed_by, one_person_mode_changed_at).

Expand-only: three columns on tenants. The API role keeps its table-level SELECT and gets no
UPDATE, so the API can read the mode but never change it; the worker has no grant on tenants.
NOT NULL with a constant default is a catalog-only change on PostgreSQL 11+, nothing is rewritten.

one_person_mode_events (new): every turn on and off, with who did it and the sign-off it rests
on, since the tenant row keeps only the latest change. Tenant-isolated (forced RLS); written by
the owner script only, so neither the API nor the worker role gets a grant.

Revision ID: 578e64c25f2e
Revises: 46b9077ad6c3
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

EVENTS = "one_person_mode_events"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

revision: str = "578e64c25f2e"
down_revision: str | None = "46b9077ad6c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("one_person_mode", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "tenants", sa.Column("one_person_mode_changed_by", sa.String(length=200), nullable=True)
    )
    op.add_column(
        "tenants",
        sa.Column("one_person_mode_changed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        EVENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("from_mode", sa.Boolean(), nullable=False),
        sa.Column("to_mode", sa.Boolean(), nullable=False),
        sa.Column("changed_by", sa.String(length=200), nullable=False),
        sa.Column("reference", sa.String(length=500), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_one_person_mode_events_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_one_person_mode_events")),
    )
    op.create_index(op.f("ix_one_person_mode_events_tenant_id"), EVENTS, ["tenant_id"])
    # Names are constants, never input.
    op.execute(f"ALTER TABLE {EVENTS} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {EVENTS} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {EVENTS} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )


def downgrade() -> None:
    op.drop_table(EVENTS)
    op.drop_column("tenants", "one_person_mode_changed_at")
    op.drop_column("tenants", "one_person_mode_changed_by")
    op.drop_column("tenants", "one_person_mode")
