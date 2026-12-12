"""Count in-flight generations per job kind (NRC-10): provider_in_flight(provider, kind).

Image and video generations have separate concurrency caps (GENERATION_MAX_IN_FLIGHT_PER_PROVIDER
and VIDEO_MAX_IN_FLIGHT_PER_PROVIDER), so a slow clip never takes an image's slot and the reverse.
The new overload counts the same in-flight states as provider_in_flight(text), for one kind. It
is a SECURITY DEFINER function returning a count only, owned and granted like the first one
(20261119_4b7d2e9f1a63): the ix_jobs_provider_in_flight index and the owner-only read policy that
migration created cover it, and only marketing_worker gets EXECUTE.

Expand-only: a new function; the one-argument function stays.

Revision ID: b3f7a2c91d58
Revises: e8a1c47b3d62
Create Date: 2026-12-10 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3f7a2c91d58"
down_revision: str | None = "e8a1c47b3d62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
FUNCTION = "provider_in_flight(text, text)"

CREATE_FUNCTION = """
CREATE FUNCTION provider_in_flight(p_provider text, p_kind text)
RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT count(*) FROM public.jobs AS j
    WHERE j.provider = p_provider
      AND j.kind = p_kind
      AND (
        (j.state IN ('RUNNING', 'CANCEL_REQUESTED') AND j.stage = 'submitting')
        OR (j.state IN ('WAITING_PROVIDER', 'CANCEL_REQUESTED') AND j.stage = 'waiting_provider')
      )
$$
"""


def upgrade() -> None:
    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {FUNCTION}")
