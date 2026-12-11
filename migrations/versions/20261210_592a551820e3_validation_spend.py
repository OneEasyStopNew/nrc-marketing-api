"""Validation spend per paid call, for the validation cost caps (NRC-26, 10 Dec 2026).

One tenant table, validation_spend, with the usual RLS (ENABLE + FORCE, tenant_isolation on
app.tenant_id): a row per live model call or OCR page of a validation job. The worker inserts it
before the call as a reservation at the call's worst case (state reserved, cost = worst case),
under a per-tenant lock and only if it fits VALIDATION_DAILY_BUDGET_USD_PER_TENANT over the last
24 hours and the job's per-check cap. After the call it is settled at the billed cost, or
released to zero when nothing was billed. The (tenant_id, job_id) index serves the per-job sum.

Grants: marketing_worker SELECT, INSERT, and UPDATE of the settlement columns only (state, cost,
usage, model, settled_at); marketing_app SELECT. No role may delete a row.

Downgrade drops the table and every recorded cost with it.

Revision ID: 592a551820e3
Revises: b5d2e8a4c6f1
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "592a551820e3"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "validation_spend"
APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
# What settling or releasing a reservation writes; nothing else of a row can change.
SETTLEMENT_COLUMNS = (
    "state, model_id, input_tokens, output_tokens, pages, cost_usd_micros, usage_reported,"
    " settled_at"
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "purpose",
            sa.Enum(
                "judge",
                "suggest",
                "image",
                "ocr",
                name="validationspendpurpose",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("model_id", sa.String(length=100), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("pages", sa.Integer(), nullable=True),
        sa.Column("estimate_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("cost_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("usage_reported", sa.Boolean(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "reserved",
                "settled",
                "released",
                name="validationspendstate",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "cost_usd_micros >= 0", name=op.f("ck_validation_spend_cost_not_negative")
        ),
        sa.CheckConstraint(
            "estimate_usd_micros >= 0", name=op.f("ck_validation_spend_estimate_not_negative")
        ),
        sa.CheckConstraint(
            "state <> 'released' OR cost_usd_micros = 0",
            name=op.f("ck_validation_spend_released_costs_nothing"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            name=op.f("fk_validation_spend_tenant_id_jobs"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_validation_spend")),
    )
    op.create_index(
        "ix_validation_spend_tenant_id_created_at",
        TABLE,
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_validation_spend_tenant_id_job_id",
        TABLE,
        ["tenant_id", "job_id"],
        unique=False,
    )
    # Table, roles and privileges are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT ON {TABLE} TO {APP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {WORKER_ROLE}")
    op.execute(f"GRANT UPDATE ({SETTLEMENT_COLUMNS}) ON {TABLE} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.drop_index("ix_validation_spend_tenant_id_job_id", table_name=TABLE)
    op.drop_index("ix_validation_spend_tenant_id_created_at", table_name=TABLE)
    op.drop_table(TABLE)
