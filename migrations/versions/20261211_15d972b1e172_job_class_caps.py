"""Per-class concurrency cap on the connector worker's leases (NRC-6).

The worker runs three classes of event: generation ("job.run"), validation ("validation.run") and
publication ("publication.dispatch"). lease_outbox_events() leases the oldest due event of any
type, so nothing bounds how many of one class run at once across worker replicas. Expand-only:
- lease_outbox_event_capped(): leases one due event of the given types only while fewer than
  `cap` of them hold a live lease. A transaction-level advisory lock per class makes the count and
  the lease one step, so two workers can't both take the last slot. The lease, attempt and
  failed-attempt rules are lease_outbox_events()'s. SECURITY DEFINER with a fixed search_path,
  EXECUTE for marketing_worker only, ids out only (the same review list as that function).
- A partial index on the live leases per event type, which the count reads. Built concurrently,
  outside the migration's transaction.
lease_outbox_events() stays as it is.

Revision ID: 15d972b1e172
Revises: c7a3e91f5b20
Create Date: 2026-12-11 14:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "15d972b1e172"
down_revision: str | None = "c7a3e91f5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
FUNCTION = "lease_outbox_event_capped(text, integer, text[], integer, text)"
INDEX = "ix_outbox_events_leased"

# The lease_seconds bounds and the attempt counting are lease_outbox_events()'s (ffd6ebe6b868).
# The advisory lock is held to the end of the worker's lease transaction, which commits right
# after this call. use_column: the OUT columns share names with outbox_events' columns.
CREATE_FUNCTION = """
CREATE FUNCTION lease_outbox_event_capped(
    owner text, lease_seconds integer, event_types text[], cap integer, class_key text
)
RETURNS TABLE (event_id uuid, tenant_id uuid, job_id uuid, event_type text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('outbox-class:' || class_key, 0));
    IF (
        SELECT count(*) FROM public.outbox_events AS o
        WHERE o.processed_at IS NULL
          AND o.leased_until IS NOT NULL
          AND o.leased_until > clock_timestamp()
          AND o.event_type = ANY(event_types)
    ) >= GREATEST(cap, 1) THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH due AS (
        SELECT o.id FROM public.outbox_events AS o
        WHERE o.processed_at IS NULL
          AND o.available_at <= clock_timestamp()
          AND (o.leased_until IS NULL OR o.leased_until <= clock_timestamp())
          AND o.event_type = ANY(event_types)
        ORDER BY o.available_at
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    UPDATE public.outbox_events AS o
    SET leased_until = clock_timestamp()
            + make_interval(secs => LEAST(GREATEST(lease_seconds, 5), 600)),
        lease_owner = owner,
        attempts = o.attempts + 1,
        failed_attempts = o.failed_attempts
            + CASE WHEN o.leased_until IS NULL THEN 0 ELSE 1 END
    FROM due
    WHERE o.id = due.id
    RETURNING o.id, o.tenant_id, o.job_id, o.event_type::text;
END
$$
"""


def upgrade() -> None:
    # Function, role and index names are the constants above, never user input.
    op.execute(CREATE_FUNCTION)
    # A new function is executable by PUBLIC by default; only the worker may lease.
    op.execute(f"REVOKE EXECUTE ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX,
            "outbox_events",
            ["event_type"],
            postgresql_where="processed_at IS NULL AND leased_until IS NOT NULL",
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX, table_name="outbox_events", postgresql_concurrently=True, if_exists=True
        )
    op.execute(f"DROP FUNCTION {FUNCTION}")
