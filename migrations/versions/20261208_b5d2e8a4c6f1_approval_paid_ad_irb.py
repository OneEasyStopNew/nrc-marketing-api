"""Paid-ad flag and optional IRB approval details on approvals (NRC-12).

When a reviewer approves a creative the screen asks "Is this a paid ad?". The answer is stored
on the approval row (paid_ad), with an optional IRB approval block: reference, board name,
approval date and note. The row already names the reviewer (approver_sub) and the exact creative
version, so the details are tied to both. They are not part of the manifest or its hash and
never block an approval.

Two checks keep the rows consistent: only an APPROVE may be marked paid, and IRB details need
paid_ad. Existing rows become paid_ad = false with no IRB details; adding a NOT NULL column with
a constant default and nullable columns rewrites nothing on PostgreSQL 11+.

approvals keeps its table-level grants (marketing_app SELECT, INSERT; marketing_worker SELECT)
and row-level security; they cover the new columns. No column-level grants exist on it.

Revision ID: b5d2e8a4c6f1
Revises: 46b9077ad6c3
Create Date: 2026-12-08 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5d2e8a4c6f1"
down_revision: str | None = "46b9077ad6c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "approvals"
PAID_AD_ONLY_ON_APPROVE = "NOT paid_ad OR decision = 'APPROVE'"
IRB_ONLY_FOR_PAID_AD = (
    "paid_ad OR (irb_reference IS NULL AND irb_board_name IS NULL"
    " AND irb_approval_date IS NULL AND irb_note IS NULL)"
)
IRB_COLUMNS = ("irb_reference", "irb_board_name", "irb_approval_date", "irb_note")


def upgrade() -> None:
    op.add_column(
        TABLE, sa.Column("paid_ad", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.add_column(TABLE, sa.Column("irb_reference", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("irb_board_name", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("irb_approval_date", sa.Date(), nullable=True))
    op.add_column(TABLE, sa.Column("irb_note", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_approvals_paid_ad_only_on_approve"), TABLE, PAID_AD_ONLY_ON_APPROVE
    )
    op.create_check_constraint(
        op.f("ck_approvals_irb_only_for_paid_ad"), TABLE, IRB_ONLY_FOR_PAID_AD
    )


def downgrade() -> None:
    # Drops the paid-ad answers and IRB details recorded since the upgrade.
    op.drop_constraint(op.f("ck_approvals_irb_only_for_paid_ad"), TABLE, type_="check")
    op.drop_constraint(op.f("ck_approvals_paid_ad_only_on_approve"), TABLE, type_="check")
    for column in (*reversed(IRB_COLUMNS), "paid_ad"):
        op.drop_column(TABLE, column)
