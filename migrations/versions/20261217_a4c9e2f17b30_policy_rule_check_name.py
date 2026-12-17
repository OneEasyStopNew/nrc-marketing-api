"""Policy rules: the computed check a rule runs (NRC-7, check names, deploy 1).

A rule names its computed check (CheckName: REQUIRED_WORDING, STUDY_FACTS, CONTACT_MATCH, ...)
instead of the code keying checks by rule id, so a new or renamed rule is checked without a code
change. Expand-only: a nullable column. Existing rows stay NULL and resolve by rule id as before
(app.services.rules.LEGACY_CHECK_NAMES), so results do not change. No backfill: rows of an active
bundle are frozen (policy graph trigger) and their content is the approved policy; today's rules
get check names through a new bundle version. No new table, so no RLS or grant change:
policy_rules already has both.

The downgrade refuses while any rule has a check name: dropping the column would lose it, and
after upgrading again a rule with a new id would run no check and one that overrode its legacy id
would silently run the old one.

Revision ID: a4c9e2f17b30
Revises: fd50f2bfa90e
Create Date: 2026-12-17 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c9e2f17b30"
down_revision: str | None = "fd50f2bfa90e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAMED_RULES = sa.text("SELECT count(*) FROM policy_rules WHERE check_name IS NOT NULL")


def upgrade() -> None:
    op.add_column("policy_rules", sa.Column("check_name", sa.String(32), nullable=True))


def downgrade() -> None:
    if count := op.get_bind().scalar(_NAMED_RULES):
        raise RuntimeError(
            f"Refusing to downgrade a4c9e2f17b30: {count} policy rule(s) name a check, and"
            " dropping the column would change which check they run. Re-import their bundles"
            " without check names under a reviewed plan first."
        )
    op.drop_column("policy_rules", "check_name")
