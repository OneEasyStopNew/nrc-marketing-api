"""Recruitment results per campaign code and day (NRC-54, NRC-63): imported totals only.

- recruitment_result_imports: one row per import run (applied, dry run or refused): who, when,
  via CSV or JSON, the file's SHA-256, row counts, and refused columns, unknown campaign codes
  and row problems in details. Never a cell value.
- recruitment_results: the current leads, screened and enrolled of one campaign code (nrc_cc)
  on one day, with its source label, who recorded it, when and via which import.
- recruitment_result_revisions: every change to a day's totals, before and after.

Totals only: no patient field exists in any of the three. Each has the usual RLS (ENABLE +
FORCE, tenant_isolation on app.tenant_id). Grants: marketing_app may read and add imports and
revisions (insert-only), and read, add and update current totals; nothing may DELETE.
marketing_worker gets nothing.

down_revision is PR 86's apply links (b7e3c91d4a52), which sits on PR 83's provider balance
entries (8985eefe38a6) on main's e9b4d2a68c15 (after release batch 3a).

Revision ID: 5c2f8e1a9d34
Revises: b7e3c91d4a52
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "5c2f8e1a9d34"
down_revision: str | None = "b7e3c91d4a52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
IMPORTS = "recruitment_result_imports"
RESULTS = "recruitment_results"
REVISIONS = "recruitment_result_revisions"
GRANTS = {IMPORTS: "SELECT, INSERT", RESULTS: "SELECT, INSERT, UPDATE", REVISIONS: "SELECT, INSERT"}
VIA = ("CSV", "JSON")
OUTCOMES = ("APPLIED", "DRY_RUN", "REFUSED")
COUNTS_IN_ORDER = (
    "leads >= 0 AND screened >= 0 AND enrolled >= 0 AND screened <= leads AND enrolled <= screened"
)


def _counts() -> list[sa.Column[int]]:
    return [
        sa.Column("leads", sa.Integer(), nullable=False),
        sa.Column("screened", sa.Integer(), nullable=False),
        sa.Column("enrolled", sa.Integer(), nullable=False),
    ]


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants"
    )


def _import_fk(name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id", "import_id"], [f"{IMPORTS}.tenant_id", f"{IMPORTS}.id"], name=name
    )


def upgrade() -> None:
    op.create_table(
        IMPORTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "via", sa.Enum(*VIA, name="importvia", native_enum=False, length=32), nullable=False
        ),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum(*OUTCOMES, name="importoutcome", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("refusal_reason", sa.String(length=64), nullable=True),
        sa.Column("source", sa.String(length=120), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("created_count", sa.Integer(), nullable=False),
        sa.Column("updated_count", sa.Integer(), nullable=False),
        sa.Column("unchanged_count", sa.Integer(), nullable=False),
        sa.Column("refused_count", sa.Integer(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        _tenant_fk(IMPORTS),
        sa.PrimaryKeyConstraint("id", name=f"pk_{IMPORTS}"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{IMPORTS}_tenant_id_id"),
    )
    op.create_index(f"ix_{IMPORTS}_recent", IMPORTS, ["tenant_id", "occurred_at"])

    op.create_table(
        RESULTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("campaign_code", sa.String(length=64), nullable=False),
        sa.Column("result_date", sa.Date(), nullable=False),
        *_counts(),
        sa.Column("source", sa.String(length=120), nullable=False),
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("recorded_by", sa.String(length=128), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(COUNTS_IN_ORDER, name=f"ck_{RESULTS}_counts_in_order"),
        _tenant_fk(RESULTS),
        _import_fk(f"fk_{RESULTS}_tenant_id_{IMPORTS}"),
        sa.PrimaryKeyConstraint("id", name=f"pk_{RESULTS}"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{RESULTS}_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "campaign_code",
            "result_date",
            name=f"uq_{RESULTS}_tenant_id_campaign_code_result_date",
        ),
    )
    op.create_index(f"ix_{RESULTS}_day", RESULTS, ["tenant_id", "result_date"])

    op.create_table(
        REVISIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("result_id", sa.Uuid(), nullable=False),
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("campaign_code", sa.String(length=64), nullable=False),
        sa.Column("result_date", sa.Date(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        *_counts(),
        sa.Column("previous_leads", sa.Integer(), nullable=True),
        sa.Column("previous_screened", sa.Integer(), nullable=True),
        sa.Column("previous_enrolled", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=120), nullable=False),
        sa.Column("recorded_by", sa.String(length=128), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(COUNTS_IN_ORDER, name=f"ck_{REVISIONS}_counts_in_order"),
        _tenant_fk(REVISIONS),
        # The generated name would pass Postgres's 63-character limit (the model names it too).
        _import_fk(f"fk_{REVISIONS}_import"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "result_id"],
            [f"{RESULTS}.tenant_id", f"{RESULTS}.id"],
            name=f"fk_{REVISIONS}_tenant_id_{RESULTS}",
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{REVISIONS}"),
    )
    op.create_index(f"ix_{REVISIONS}_result", REVISIONS, ["tenant_id", "result_id", "version"])
    op.create_index(f"ix_{REVISIONS}_import", REVISIONS, ["tenant_id", "import_id"])

    # Table and role names are the constants above, never user input.
    for table, grant in GRANTS.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT {grant} ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    # Destroys every imported total and the import audit; the figures read "not reported yet"
    # until NRC's files are imported again.
    op.drop_table(REVISIONS)
    op.drop_table(RESULTS)
    op.drop_table(IMPORTS)
