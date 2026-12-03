"""Worker autoscaling signal (NRC-26): outbox_backlog() counts pending outbox events.

KEDA's PostgreSQL scaler runs `SELECT outbox_backlog(ARRAY['job.run'])` as marketing_worker to
size the connector worker Deployment (deploy/helm/nrc-marketing-api, worker.keda). outbox_events
has FORCE RLS and the worker sees no rows without a tenant bound, so a plain count would always
read 0; this SECURITY DEFINER function returns a number only: no ids, no tenant data.

Pending means what a worker has to work on now: not processed, and due (available_at passed),
whether leased right now or not. Counting leased events keeps the replicas that are working on
them from being scaled away mid-step. Events waiting out a backoff (polls, retries) are not
counted until they are due again. The filter matches the lease function's, so the
ix_outbox_events_due partial index serves it.

Additive only (a new function and a grant), so the previous release runs unchanged against it.

Deployment requirements, the same as for lease_outbox_events() (20261109_ffd6ebe6b868): the
function's owner (the role running this migration) owns outbox_events, whose outbox_lease
policy lets only that role see every tenant's rows; only marketing_worker gets EXECUTE.

Revision ID: 292d90b00062
Revises: c4e7a2b9d150
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "292d90b00062"
down_revision: str | None = "c4e7a2b9d150"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
FUNCTION = "outbox_backlog(text[])"

CREATE_FUNCTION = """
CREATE FUNCTION outbox_backlog(event_types text[])
RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT count(*) FROM public.outbox_events AS o
    WHERE o.processed_at IS NULL
      AND o.available_at <= clock_timestamp()
      AND o.event_type = ANY(event_types)
$$
"""


def upgrade() -> None:
    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {FUNCTION}")
