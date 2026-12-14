"""Recruitment results by stage group, with a source on every row (NRC-54, 10 Dec decision).

NRC Connect's recruitment module is the system of record; a manual import is the stop-gap. Both
write through one writer, so every row now says who wrote it.

- recruitment_results and recruitment_result_revisions: six counts per code and day, one per
  stage group (lead, contacted, screened, enrolled, not_eligible, lost). leads becomes lead
  (and previous_leads previous_lead); the other groups are added at 0 for existing rows. The
  old "enrolled <= screened <= leads" check goes: a count is how many reached the group that
  day, so a day's counts are not a funnel. Counts must still be >= 0.
- source on all three tables: manual_import or recruitment_module, with a CHECK. The free-text
  label the importer typed moves to recruitment_result_imports.label; existing rows become
  manual_import (only the import has written so far).
- recruitment_result_imports.skipped_count: rows skipped because their campaign code is on no
  ad run in the tenant.
- ix_ad_runs_campaign_code (tenant_id, campaign_code): the writer looks up each code's ad runs
  and their ad account time zone. ad_runs is small, so a plain CREATE INDEX.

Grants and RLS are unchanged (the tables keep ENABLE + FORCE and tenant_isolation).

Revision ID: fd50f2bfa90e
Revises: 5c2f8e1a9d34
Create Date: 2026-12-10 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "fd50f2bfa90e"
down_revision: str | None = "5c2f8e1a9d34"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IMPORTS = "recruitment_result_imports"
RESULTS = "recruitment_results"
REVISIONS = "recruitment_result_revisions"
COUNT_TABLES = (RESULTS, REVISIONS)
NEW_GROUPS = ("contacted", "not_eligible", "lost")
GROUPS = ("lead", "contacted", "screened", "enrolled", "not_eligible", "lost")
SOURCE_KNOWN = "source IN ('manual_import', 'recruitment_module')"
COUNTS_NOT_NEGATIVE = " AND ".join(f"{group} >= 0" for group in GROUPS)
# The names 5c2f8e1a9d34 gave its checks: the naming convention prefixed the given name again
# (and shortened the second past Postgres's 63 characters).
OLD_CHECK_NAMES = {
    RESULTS: "ck_recruitment_results_ck_recruitment_results_counts_in_order",
    REVISIONS: "ck_recruitment_result_revisions_ck_recruitment_result_r_ec32",
}
OLD_COUNTS_IN_ORDER = (
    "leads >= 0 AND screened >= 0 AND enrolled >= 0 AND screened <= leads AND enrolled <= screened"
)


def _add_source(table: str) -> None:
    # Existing rows were all written by the manual import; new rows must name their source.
    op.add_column(
        table,
        sa.Column("source", sa.String(length=32), server_default="manual_import", nullable=False),
    )
    op.alter_column(table, "source", existing_type=sa.String(length=32), server_default=None)
    op.create_check_constraint(op.f(f"ck_{table}_source"), table, SOURCE_KNOWN)


def _add_zero_counts(table: str, names: Sequence[str]) -> None:
    for name in names:
        op.add_column(table, sa.Column(name, sa.Integer(), server_default="0", nullable=False))
        op.alter_column(table, name, existing_type=sa.Integer(), server_default=None)


def upgrade() -> None:
    op.alter_column(IMPORTS, "source", new_column_name="label")
    _add_source(IMPORTS)
    _add_zero_counts(IMPORTS, ["skipped_count"])

    for table in COUNT_TABLES:
        op.drop_constraint(op.f(OLD_CHECK_NAMES[table]), table, type_="check")
        op.alter_column(table, "leads", new_column_name="lead")
        _add_zero_counts(table, NEW_GROUPS)
        op.drop_column(table, "source")
        _add_source(table)
        op.create_check_constraint(
            op.f(f"ck_{table}_counts_not_negative"), table, COUNTS_NOT_NEGATIVE
        )

    op.alter_column(REVISIONS, "previous_leads", new_column_name="previous_lead")
    for name in NEW_GROUPS:
        op.add_column(REVISIONS, sa.Column(f"previous_{name}", sa.Integer(), nullable=True))
    # A revision that replaced earlier totals had 0 in the groups that did not exist yet.
    op.execute(f"ALTER TABLE {REVISIONS} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        f"UPDATE {REVISIONS} SET previous_contacted = 0, previous_not_eligible = 0,"  # noqa: S608  constants only
        " previous_lost = 0 WHERE previous_lead IS NOT NULL"
    )
    op.execute(f"ALTER TABLE {REVISIONS} FORCE ROW LEVEL SECURITY")
    op.create_index("ix_ad_runs_campaign_code", "ad_runs", ["tenant_id", "campaign_code"])


def downgrade() -> None:
    # Loses the contacted, not_eligible and lost counts and which source wrote each row; the
    # label comes back from the run. Rows out of the old funnel order are kept (NOT VALID).
    op.drop_index("ix_ad_runs_campaign_code", table_name="ad_runs")
    for name in NEW_GROUPS:
        op.drop_column(REVISIONS, f"previous_{name}")
    op.alter_column(REVISIONS, "previous_lead", new_column_name="previous_leads")

    for table in (*COUNT_TABLES, IMPORTS):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    for table in COUNT_TABLES:
        op.drop_constraint(op.f(f"ck_{table}_counts_not_negative"), table, type_="check")
        op.drop_constraint(op.f(f"ck_{table}_source"), table, type_="check")
        op.drop_column(table, "source")
        op.add_column(table, sa.Column("source", sa.String(length=120), nullable=True))
        op.execute(
            f"UPDATE {table} AS t SET source = i.label FROM {IMPORTS} AS i"  # noqa: S608  constants only
            " WHERE i.tenant_id = t.tenant_id AND i.id = t.import_id"
        )
        op.alter_column(table, "source", existing_type=sa.String(length=120), nullable=False)
        for name in NEW_GROUPS:
            op.drop_column(table, name)
        op.alter_column(table, "lead", new_column_name="leads")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {OLD_CHECK_NAMES[table]}"
            f" CHECK ({OLD_COUNTS_IN_ORDER}) NOT VALID"
        )
    for table in (*COUNT_TABLES, IMPORTS):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.drop_column(IMPORTS, "skipped_count")
    op.drop_constraint(op.f(f"ck_{IMPORTS}_source"), IMPORTS, type_="check")
    op.drop_column(IMPORTS, "source")
    op.alter_column(IMPORTS, "label", new_column_name="source")
