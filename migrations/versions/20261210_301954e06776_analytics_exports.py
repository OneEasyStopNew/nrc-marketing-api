"""Asynchronous analytics exports (NRC-45).

analytics_exports holds one requested file of a tenant's aggregate analytics: its filters, the
scope fixed at request time, its state (queued, running, ready, failed, expired) and, once
stored, the private object's key, version and checksum. Aggregates only: no personal data.
Same tenant pattern as the other tables (RLS on app.tenant_id, ENABLE + FORCE).

The export is built by the connector worker from an outbox event with no job
("analytics_export.run"), so the job_id_unless_domain_event CHECK on outbox_events gains that
prefix. The new CHECK is looser than the old one, so every existing row still passes; it scans
outbox_events once under its lock, as 8e41b6d0a7c3 did.

Grants: marketing_app requests and reads exports (SELECT, INSERT); marketing_worker builds and
expires them (SELECT, and UPDATE of the state and file columns only). analytics_exports_to_sweep() is the expiry sweep's only
cross-tenant read: a SECURITY DEFINER function returning ids of stored files past their expiry,
with the same deployment requirements as lease_outbox_events() (20261109_ffd6ebe6b868): the
function owner (the role running this migration) owns the table, neither login role is a member
of it, and only marketing_worker gets EXECUTE. The owner-only SELECT policy lets it see every
tenant's rows.

Revision ID: 301954e06776
Revises: b5d2e8a4c6f1
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "301954e06776"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
TABLE = "analytics_exports"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
OWNER_POLICY = "analytics_export_sweep"
FUNCTION = "analytics_exports_to_sweep(integer)"
STATES = ("queued", "running", "ready", "failed", "expired")
FORMATS = ("csv", "json")
READY_HAS_OBJECT = (
    "state <> 'ready' OR (s3_key IS NOT NULL AND size_bytes IS NOT NULL AND expires_at IS NOT NULL)"
)
OUTBOX_CHECK = "job_id_unless_domain_event"
OLD_JOB_ID_CHECK = "job_id IS NOT NULL OR event_type ~ '^(policy_bundle|study|draft)\\.'"
NEW_JOB_ID_CHECK = (
    "job_id IS NOT NULL OR event_type ~ '^(policy_bundle|study|draft|analytics_export)\\.'"
)
# What the worker changes as it builds and expires an export: never the filters, the scope or
# who asked.
WORKER_COLUMNS = (
    "state",
    "attempts",
    "failure_code",
    "bucket",
    "s3_key",
    "s3_version_id",
    "size_bytes",
    "checksum_sha256",
    "updated_at",
    "started_at",
    "completed_at",
    "expires_at",
    "bytes_deleted_at",
)
STORED = sa.text("s3_key IS NOT NULL AND bytes_deleted_at IS NULL")

# Stored files (ready, or a failed run's leftover) whose expiry has passed and whose bytes are
# not confirmed gone. Ids only; batch is clamped to 1..100.
CREATE_FUNCTION = """
CREATE FUNCTION analytics_exports_to_sweep(batch integer)
RETURNS TABLE (export_id uuid, tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT e.id, e.tenant_id
    FROM public.analytics_exports AS e
    WHERE e.s3_key IS NOT NULL
      AND e.bytes_deleted_at IS NULL
      AND e.expires_at <= clock_timestamp()
    ORDER BY e.expires_at
    LIMIT LEAST(GREATEST(batch, 1), 100)
$$
"""


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _timestamp(name: str, *, now: bool = False) -> sa.Column[object]:
    default = sa.text("now()") if now else None
    return sa.Column(name, sa.DateTime(timezone=True), server_default=default, nullable=not now)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("state", _enum("exportstate", *STATES), nullable=False),
        sa.Column("format", _enum("exportformat", *FORMATS), nullable=False),
        sa.Column("from_date", sa.Date(), nullable=False),
        sa.Column("to_date", sa.Date(), nullable=False),
        sa.Column("time_zone", sa.String(length=64), nullable=False),
        sa.Column("study_id", sa.Uuid(), nullable=True),
        sa.Column("study_ids", sa.ARRAY(sa.Uuid()), nullable=False),
        sa.Column("include_spend", sa.Boolean(), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("bucket", sa.String(length=63), nullable=True),
        sa.Column("s3_key", sa.String(length=1024), nullable=True),
        sa.Column("s3_version_id", sa.String(length=1024), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("checksum_sha256", sa.String(length=64), nullable=True),
        _timestamp("created_at", now=True),
        _timestamp("updated_at", now=True),
        _timestamp("started_at"),
        _timestamp("completed_at"),
        _timestamp("expires_at"),
        _timestamp("bytes_deleted_at"),
        sa.CheckConstraint(
            "to_date >= from_date", name=op.f("ck_analytics_exports_dates_in_order")
        ),
        sa.CheckConstraint(READY_HAS_OBJECT, name=op.f("ck_analytics_exports_ready_has_object")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_analytics_exports_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analytics_exports")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_analytics_exports_tenant_id_id")),
    )
    op.create_index("ix_analytics_exports_tenant_id_created_at", TABLE, ["tenant_id", "created_at"])
    op.create_index(
        "ix_analytics_exports_tenant_id_active",
        TABLE,
        ["tenant_id"],
        postgresql_where=sa.text("state IN ('queued', 'running')"),
    )
    op.create_index("ix_analytics_exports_expiry", TABLE, ["expires_at"], postgresql_where=STORED)
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"CREATE POLICY {OWNER_POLICY} ON {TABLE} FOR SELECT TO CURRENT_USER USING (true)")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")
    op.execute(f"GRANT SELECT ON {TABLE} TO {WORKER_ROLE}")
    op.execute(f"GRANT UPDATE ({', '.join(WORKER_COLUMNS)}) ON {TABLE} TO {WORKER_ROLE}")
    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")

    op.drop_constraint(op.f(f"ck_outbox_events_{OUTBOX_CHECK}"), "outbox_events", "check")
    op.create_check_constraint(OUTBOX_CHECK, "outbox_events", NEW_JOB_ID_CHECK)


def downgrade() -> None:
    # Forgets every export. Files still stored stay in the bucket under analytics-exports/ until
    # they are deleted by hand (aggregates only, no personal data).
    op.drop_constraint(op.f(f"ck_outbox_events_{OUTBOX_CHECK}"), "outbox_events", "check")
    op.execute("ALTER TABLE outbox_events NO FORCE ROW LEVEL SECURITY")
    try:
        op.execute("DELETE FROM outbox_events WHERE event_type = 'analytics_export.run'")
    finally:
        op.execute("ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY")
    op.create_check_constraint(OUTBOX_CHECK, "outbox_events", OLD_JOB_ID_CHECK)

    op.execute(f"DROP FUNCTION {FUNCTION}")
    op.drop_index("ix_analytics_exports_expiry", table_name=TABLE, postgresql_where=STORED)
    op.drop_index(
        "ix_analytics_exports_tenant_id_active",
        table_name=TABLE,
        postgresql_where=sa.text("state IN ('queued', 'running')"),
    )
    op.drop_index("ix_analytics_exports_tenant_id_created_at", table_name=TABLE)
    op.drop_table(TABLE)
