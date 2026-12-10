"""Usage reconciliation, computed balances, billing alerts and tenant allocations (NRC-42, NRC-43).

Expand-only. On jobs:
- provider_estimate_basis (QUOTE or RESERVE_CEILING): since PR #73 a token-priced model that
  quotes no dollar price (Marketing Studio) is priced at GENERATION_UNPRICED_RESERVE_USD_PER_IMAGE
  and saved in the same column as a real quote; the basis says which it is. Jobs priced before
  this revision are backfilled: Marketing Studio could only be priced at the reserve (before #73
  such a job failed ESTIMATE_NOT_PRICED), every other model with an estimate at its quote.
- provider_cost_actual_source and provider_cost_confirmed_at: set when the hourly reconciliation
  confirms a billed job's cost from the provider's usage report.
- ix_jobs_provider_billed, built concurrently: the reconciliation reads billed jobs by time.

Two global tables (no tenant_id, no RLS), the provider_spend exception: usage_reconciliation_runs
(one row per hourly run, counts only) and provider_usage_buckets (the usage report's hours for the
environment's key, identified by a fingerprint, never the key id). Only marketing_worker gets
grants; the API reads neither.

Three tenant tables with the usual RLS (ENABLE + FORCE, tenant_isolation on app.tenant_id):
usage_balance_records (the balance each run computed, basis COMPUTED), billing_alerts (open and
cleared alerts) and tenant_allocations (an administrator's monthly cap, insert-only).

Grants, each only to the role whose code uses it:
- marketing_worker: runs SELECT, INSERT, UPDATE; buckets SELECT, INSERT and UPDATE (last_seen_at)
  only; balance records SELECT, INSERT; alerts SELECT, INSERT and UPDATE (cleared_at) only;
  allocations SELECT (checked when a job reserves); provider_balance_entries SELECT (the computed
  balance reads the recorded figures; 8985eefe38a6 owns that table's marketing_app grant).
- marketing_app: balance records SELECT; alerts SELECT; allocations SELECT, INSERT.

Two SECURITY DEFINER functions, EXECUTE for the worker only, ids and amounts only: the worker
sees one tenant at a time, so usage_billed_jobs() lists billed jobs of every tenant in a time
range, and usage_tenants() lists the tenants a run computes a balance and alerts for. The first
reads jobs through the owner's existing provider_in_flight policy; owner-only SELECT policies on
provider_balance_entries and billing_alerts (usage_tenants) serve the second.

Revision ID: b7e41c9a5d38
Revises: 8985eefe38a6
Create Date: 2026-12-10 19:00:00.000000
"""

from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision: str = "b7e41c9a5d38"
down_revision: str | None = "8985eefe38a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
RUNS = "usage_reconciliation_runs"
BUCKETS = "provider_usage_buckets"
RECORDS = "usage_balance_records"
ALERTS = "billing_alerts"
ALLOCATIONS = "tenant_allocations"
BALANCE_ENTRIES = "provider_balance_entries"
TENANT_TABLES = (RECORDS, ALERTS, ALLOCATIONS)
APP_GRANTS = {RECORDS: "SELECT", ALERTS: "SELECT", ALLOCATIONS: "SELECT, INSERT"}
WORKER_GRANTS = {
    RUNS: "SELECT, INSERT, UPDATE",
    BUCKETS: "SELECT, INSERT, UPDATE (last_seen_at)",
    RECORDS: "SELECT, INSERT",
    ALERTS: "SELECT, INSERT, UPDATE (cleared_at)",
    ALLOCATIONS: "SELECT",
    BALANCE_ENTRIES: "SELECT",
}
BILLED_INDEX = "ix_jobs_provider_billed"
TENANTS_POLICY = "usage_tenants"
BILLED_FUNCTION = "usage_billed_jobs(text, timestamptz, timestamptz, integer)"
TENANTS_FUNCTION = "usage_tenants(text, timestamptz)"
# Billed jobs of one provider whose bill time (completion, else last update, as GET /usage/balance
# counts it) is in [p_start, p_end), oldest first. p_limit is clamped to 1..100000; the caller
# treats a full page as an error rather than reconciling part of a range.
CREATE_BILLED_FUNCTION = """
CREATE FUNCTION usage_billed_jobs(
    p_provider text, p_start timestamptz, p_end timestamptz, p_limit integer
)
RETURNS TABLE (
    tenant_id uuid,
    job_id uuid,
    model text,
    billed_at timestamptz,
    estimate_usd_micros bigint,
    actual_usd_micros bigint
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT j.tenant_id, j.id, j.model, COALESCE(j.completed_at, j.updated_at),
           j.provider_cost_estimate_usd_micros, j.provider_cost_actual_usd_micros
    FROM public.jobs AS j
    WHERE j.provider = p_provider
      AND j.provider_spend_state = 'COMMITTED'
      AND COALESCE(j.completed_at, j.updated_at) >= p_start
      AND COALESCE(j.completed_at, j.updated_at) < p_end
    ORDER BY 4, 2
    LIMIT LEAST(GREATEST(p_limit, 1), 100000)
$$
"""
# Tenants with a recorded balance figure for the provider, with a priced job of it created
# since p_since (alerts about refused or unconfirmed generations need no figure), or with an open
# alert (so it is cleared once its condition is gone, however long the tenant has been idle).
CREATE_TENANTS_FUNCTION = """
CREATE FUNCTION usage_tenants(p_provider text, p_since timestamptz)
RETURNS TABLE (tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT e.tenant_id FROM public.provider_balance_entries AS e WHERE e.provider = p_provider
    UNION
    SELECT j.tenant_id FROM public.jobs AS j
    WHERE j.provider = p_provider
      AND j.provider_spend_state IS NOT NULL
      AND j.created_at >= p_since
    UNION
    SELECT a.tenant_id FROM public.billing_alerts AS a
    WHERE a.provider = p_provider AND a.cleared_at IS NULL
$$
"""
BACKFILL = """
UPDATE jobs SET provider_estimate_basis = CASE
    WHEN model = 'marketing-studio/image' THEN 'RESERVE_CEILING' ELSE 'QUOTE' END
WHERE provider_cost_estimate_usd_micros IS NOT NULL AND provider_estimate_basis IS NULL
"""


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _created_at() -> sa.Column[datetime]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _jobs_columns() -> None:
    op.add_column("jobs", sa.Column("provider_estimate_basis", sa.String(length=32), nullable=True))
    op.execute(BACKFILL)
    op.add_column(
        "jobs",
        sa.Column(
            "provider_cost_actual_source",
            _enum("actualcostsource", "USAGE_FLAT", "USAGE_SINGLE"),
            nullable=True,
        ),
    )
    op.add_column(
        "jobs", sa.Column("provider_cost_confirmed_at", sa.DateTime(timezone=True), nullable=True)
    )


def _count(name: str) -> sa.Column[int]:
    return sa.Column(name, sa.Integer(), server_default=sa.text("0"), nullable=False)


def _global_tables() -> None:
    op.create_table(
        RUNS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("key_ref", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            _enum("reconciliationstatus", "RUNNING", "SUCCEEDED", "FAILED"),
            nullable=False,
        ),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        _count("buckets_read"),
        _count("rows_skipped"),
        _count("hours_matched"),
        _count("hours_mismatched"),
        _count("jobs_confirmed"),
        sa.Column(
            "confirmed_usd_micros", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.CheckConstraint(
            "window_end > window_start", name="ck_usage_reconciliation_runs_window_ordered"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_usage_reconciliation_runs"),
    )
    op.create_index("ix_usage_reconciliation_runs_latest", RUNS, ["provider", "started_at"])
    op.create_table(
        BUCKETS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("key_ref", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("unit_price_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("cost_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_provider_usage_buckets_quantity_positive"),
        sa.CheckConstraint(
            "unit_price_usd_micros >= 0", name="ck_provider_usage_buckets_unit_price_not_negative"
        ),
        sa.CheckConstraint(
            "cost_usd_micros >= 0", name="ck_provider_usage_buckets_cost_not_negative"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            [f"{RUNS}.id"],
            name="fk_provider_usage_buckets_run_id_usage_reconciliation_runs",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_provider_usage_buckets"),
        sa.UniqueConstraint(
            "provider",
            "key_ref",
            "model",
            "hour",
            "quantity",
            "unit_price_usd_micros",
            "cost_usd_micros",
            name="uq_provider_usage_buckets_figures",
        ),
    )
    op.create_index("ix_provider_usage_buckets_hour", BUCKETS, ["provider", "key_ref", "hour"])


def _tenant_tables() -> None:
    op.create_table(
        RECORDS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("basis", _enum("balancerecordbasis", "COMPUTED"), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("amount_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("billed_confirmed_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("billed_estimated_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("billed_at_reserve_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("reserved_usd_micros", sa.BigInteger(), nullable=False),
        sa.Column("snapshot_as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stale", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_usage_balance_records_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            [f"{RUNS}.id"],
            name="fk_usage_balance_records_run_id_usage_reconciliation_runs",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_usage_balance_records"),
    )
    op.create_index(
        "ix_usage_balance_records_latest", RECORDS, ["tenant_id", "provider", "computed_at"]
    )
    op.create_table(
        ALERTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column(
            "kind",
            _enum(
                "billingalertkind",
                "LOW_BALANCE",
                "STALE_SNAPSHOT",
                "RECHARGE_NEEDED",
                "UNCONFIRMED_USAGE",
            ),
            nullable=False,
        ),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("amount_usd_micros", sa.BigInteger(), nullable=True),
        sa.Column("count", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_billing_alerts_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_billing_alerts"),
    )
    op.create_index(
        "uq_billing_alerts_open",
        ALERTS,
        ["tenant_id", "provider", "kind"],
        unique=True,
        postgresql_where=sa.text("cleared_at IS NULL"),
    )
    op.create_index("ix_billing_alerts_recent", ALERTS, ["tenant_id", "opened_at"])
    op.create_table(
        ALLOCATIONS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("period", _enum("allocationperiod", "MONTH"), nullable=False),
        sa.Column("amount_usd_micros", sa.BigInteger(), nullable=True),
        sa.Column("set_by", sa.String(length=128), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "amount_usd_micros IS NULL OR amount_usd_micros >= 0",
            name="ck_tenant_allocations_amount_not_negative",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_tenant_allocations_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tenant_allocations"),
    )
    op.create_index(
        "ix_tenant_allocations_latest", ALLOCATIONS, ["tenant_id", "provider", "created_at"]
    )
    # Table and role names are the constants above, never user input.
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT {APP_GRANTS[table]} ON {table} TO {APP_ROLE}")


def upgrade() -> None:
    _jobs_columns()
    _global_tables()
    _tenant_tables()
    for table, grant in WORKER_GRANTS.items():
        op.execute(f"GRANT {grant} ON {table} TO {WORKER_ROLE}")
    # FORCE RLS applies to the owner too; these let the function owner list tenants with figures
    # or open alerts. The app roles are not members of the owner role, so they never match.
    for table in (BALANCE_ENTRIES, ALERTS):
        op.execute(
            f"CREATE POLICY {TENANTS_POLICY} ON {table} FOR SELECT TO CURRENT_USER USING (true)"
        )
    for function, body in (
        (BILLED_FUNCTION, CREATE_BILLED_FUNCTION),
        (TENANTS_FUNCTION, CREATE_TENANTS_FUNCTION),
    ):
        op.execute(body)
        # A new function is executable by PUBLIC by default; only the worker may call it.
        op.execute(f"REVOKE EXECUTE ON FUNCTION {function} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {function} TO {WORKER_ROLE}")
    # jobs is live: build the index without blocking writes, outside the migration transaction.
    with op.get_context().autocommit_block():
        op.create_index(
            BILLED_INDEX,
            "jobs",
            ["provider", sa.text("COALESCE(completed_at, updated_at)")],
            postgresql_where=sa.text("provider_spend_state = 'COMMITTED'"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    # Destroys the reconciliation history, computed balances, alerts and allocations, and the
    # confirmed costs' source; the confirmed amounts stay on the jobs.
    with op.get_context().autocommit_block():
        op.drop_index(BILLED_INDEX, table_name="jobs", postgresql_concurrently=True, if_exists=True)
    op.execute(f"DROP FUNCTION {TENANTS_FUNCTION}")
    op.execute(f"DROP FUNCTION {BILLED_FUNCTION}")
    op.execute(f"DROP POLICY {TENANTS_POLICY} ON {BALANCE_ENTRIES}")
    # Only the grant the upgrade added; 8985eefe38a6 owns the API role's grants on this table.
    op.execute("REVOKE SELECT ON provider_balance_entries FROM marketing_worker")
    for table in (ALLOCATIONS, ALERTS, RECORDS, BUCKETS, RUNS):
        op.drop_table(table)
    op.drop_column("jobs", "provider_cost_confirmed_at")
    op.drop_column("jobs", "provider_cost_actual_source")
    op.drop_column("jobs", "provider_estimate_basis")
