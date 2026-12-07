"""Each study snapshot keeps its approved title and recruitment dates (NRC-2).

study_snapshots gains:
- title: the title approved with that snapshot. Until now only studies.title existed, and the
  import overwrote it with each new snapshot, so history showed the newest title on old
  versions. Existing snapshots get the study's current title, the only one stored so far.
- title_source: "source" when the title came with the snapshot from its source, "inferred" when
  this migration copied it from the study. Every existing snapshot is "inferred" (its title may
  not be the one it was approved with); snapshots imported from now on are "source". A check
  keeps it to these two values.
- recruitment_starts_at / recruitment_ends_at: the source's approved recruitment window
  (timestamptz, half-open). Nullable: a date the source did not give stays unknown, and an open
  end is an open-ended study. A check keeps the end after the start when both are set.

RLS is unchanged (the tenant_isolation policy covers the new columns). The app role's
table-level SELECT covers them too, and it still cannot write snapshots.

study_snapshots and studies force row level security, so even the owner only sees the current
tenant's rows. The title backfill switches FORCE off on both for the length of this transaction
to reach every tenant, then back on; the DDL is transactional, so a failure leaves FORCE on.
Both tables are small (a few rows per tenant), so the backfill and SET NOT NULL are quick.

Downgrade drops the checks and the four columns; the per-snapshot titles, their sources and the
dates are lost and studies.title stays.

Revision ID: 5711036cd794
Revises: 5d8f1c2a9e47
Create Date: 2026-12-02 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5711036cd794"
down_revision: str | None = "5d8f1c2a9e47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "study_snapshots"
DATE_COLUMNS = ("recruitment_starts_at", "recruitment_ends_at")
CHECK = "recruitment_dates_in_order"
TITLE_SOURCE_CHECK = "title_source_known"
TITLE_SOURCE = sa.Enum("source", "inferred", name="titlesource", native_enum=False, length=32)
# Every snapshot stored so far gets the study's current title, marked as inferred: it may not be
# the title that snapshot was approved with.
BACKFILL_TITLES = """
UPDATE study_snapshots AS s SET title = st.title, title_source = 'inferred'
FROM studies AS st
WHERE st.tenant_id = s.tenant_id AND st.id = s.study_id
"""
# Both tables force RLS; names are these constants, never user input.
FORCED_TABLES = ("study_snapshots", "studies")


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("title", sa.String(length=300), nullable=True))
    op.add_column(TABLE, sa.Column("title_source", TITLE_SOURCE, nullable=True))
    for name in DATE_COLUMNS:
        op.add_column(TABLE, sa.Column(name, sa.DateTime(timezone=True), nullable=True))

    for table in FORCED_TABLES:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(BACKFILL_TITLES)
    for table in FORCED_TABLES:
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.alter_column(TABLE, "title", existing_type=sa.String(length=300), nullable=False)
    op.alter_column(TABLE, "title_source", existing_type=TITLE_SOURCE, nullable=False)
    op.create_check_constraint(
        op.f(f"ck_{TABLE}_{CHECK}"), TABLE, "recruitment_ends_at > recruitment_starts_at"
    )
    op.create_check_constraint(
        op.f(f"ck_{TABLE}_{TITLE_SOURCE_CHECK}"), TABLE, "title_source IN ('source', 'inferred')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f(f"ck_{TABLE}_{TITLE_SOURCE_CHECK}"), TABLE, type_="check")
    op.drop_constraint(op.f(f"ck_{TABLE}_{CHECK}"), TABLE, type_="check")
    for name in reversed(DATE_COLUMNS):
        op.drop_column(TABLE, name)
    op.drop_column(TABLE, "title_source")
    op.drop_column(TABLE, "title")
