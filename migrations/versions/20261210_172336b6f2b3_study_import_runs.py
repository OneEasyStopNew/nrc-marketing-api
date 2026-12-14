"""Study import runs (NRC-72): an append-only record of each committed eClinPro CSV import.

One row per import sent with commit true: who ran it, when, the file's sha256 (never the file)
and the counts of created, new version, unchanged and refused rows, and whether it was refused
whole (a refused row, so nothing was saved). A dry run writes none. Tenant pattern (RLS on
app.tenant_id, FORCE); the API role may only read and insert, like ad_run_events.

Revision ID: 172336b6f2b3
Revises: c7d41a9e2f58
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "172336b6f2b3"
down_revision: str | None = "c7d41a9e2f58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
TABLE = "study_import_runs"
INDEX = "ix_study_import_runs_tenant_id_run_at"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("run_by", sa.String(length=200), nullable=False),
        sa.Column(
            "run_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("created", sa.Integer(), nullable=False),
        sa.Column("new_version", sa.Integer(), nullable=False),
        sa.Column("unchanged", sa.Integer(), nullable=False),
        sa.Column("refused", sa.Integer(), nullable=False),
        sa.Column("refused_whole", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_study_import_runs_file_sha256_hex")
        ),
        sa.CheckConstraint(
            "created >= 0 AND new_version >= 0 AND unchanged >= 0 AND refused >= 0",
            name=op.f("ck_study_import_runs_counts_not_negative"),
        ),
        sa.CheckConstraint(
            "refused_whole = (refused > 0)",
            name=op.f("ck_study_import_runs_refused_whole_when_refused"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_study_import_runs_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_study_import_runs")),
    )
    op.create_index(INDEX, TABLE, ["tenant_id", "run_at"], unique=False)
    # The table, role and policy text are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")


def downgrade() -> None:
    # Dropping the table also drops its policy and grant. Local development only: it deletes
    # the import history.
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
