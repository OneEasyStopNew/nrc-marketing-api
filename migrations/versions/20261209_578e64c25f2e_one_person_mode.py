"""One-person mode per tenant (NRC-65).

tenants.one_person_mode lets one login that holds every capability approve its own post, run
its own ads and approve and activate its own rule bundle. Off for every tenant (the default);
an operator turns it on with scripts/set_one_person_mode.py, which also records who changed it
and when (one_person_mode_changed_by, one_person_mode_changed_at).

Expand-only: three columns on tenants. The API role keeps its table-level SELECT and gets no
UPDATE, so the API can read the mode but never change it; the worker has no grant on tenants.
NOT NULL with a constant default is a catalog-only change on PostgreSQL 11+, nothing is rewritten.

Revision ID: 578e64c25f2e
Revises: 46b9077ad6c3
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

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


def downgrade() -> None:
    op.drop_column("tenants", "one_person_mode_changed_at")
    op.drop_column("tenants", "one_person_mode_changed_by")
    op.drop_column("tenants", "one_person_mode")
