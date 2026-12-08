"""Policy rules: what a violation becomes (NRC-4, bundle v1.0).

The bundle's outcome_policy.on_violation (FAIL, NEEDS_REVIEW, UNABLE_TO_ASSESS, ADVISORY) is stored
on each rule row. Expand-only: a column with a default, so existing rows and the editor keep
today's behaviour (FAIL). Nothing reads it yet; NRC-7 applies it. No new table, so no RLS or grant
change: policy_rules already has both.

Revision ID: 5d2a7c91b3e4
Revises: 46b9077ad6c3
Create Date: 2026-12-08 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d2a7c91b3e4"
down_revision: str | None = "46b9077ad6c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "policy_rules",
        sa.Column("violation_outcome", sa.String(32), server_default="FAIL", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("policy_rules", "violation_outcome")
