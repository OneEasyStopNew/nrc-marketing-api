"""Authenticated operator identity on job_operator_actions (NRC-6).

Replay and settle move from the operator script (marketing_worker, self-declared --operator) to
API endpoints behind the job:operate capability, so each new row names the caller's Cognito
user. Expand-only:
- operator_sub (nullable): the token subject of an API action.
- operator_source ('script' or 'api', default 'script'): existing rows are script rows and stay
  readable as they are.
- A check that an 'api' row has operator_sub, added NOT VALID and validated in its own transaction
  at the end, so the add does not scan the table under a lock.
- marketing_app gets INSERT (the endpoints write the rows); marketing_worker loses SELECT and
  INSERT, since no worker code reads or writes these rows any more and a worker login must not
  record an operator action.

Settling a job also settles its share of provider_spend, which only the worker may update
(3fb9adf5dfbe). Instead of giving marketing_app UPDATE on the global counters,
settle_operator_spend() (SECURITY DEFINER, EXECUTE for marketing_app only) settles exactly one
job of the current tenant, once, and only in the operator case: the job is CANCELLED, or UNKNOWN
with no unprocessed run event (the worker stopped); its credits are HELD and its spend is still
RESERVED. It moves that job's own estimate (or the given actual cost, bounded) and nothing else.
The function runs as the owner, which forced RLS also binds: the tenant_isolation policies
(no role restriction) give it the caller's tenant, and nothing else, on jobs and
credit_reservations; the existing outbox_lease policy lets it see the job's run events.

Revision ID: c7a3e91f5b20
Revises: b5d2e8a4c6f1
Create Date: 2026-12-11 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7a3e91f5b20"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
TABLE = "job_operator_actions"
SCRIPT_SOURCE = "script"
CHECK = f"ck_{TABLE}_api_action_has_sub"
FUNCTION = "settle_operator_spend(uuid, boolean, bigint)"

# State values are ExecutionState, ReservationState and SpendState values (app/models). The tenant
# expression is the tenant_isolation policies' one; 1000000000 is the settle request's bound
# (app.schemas.jobs.MAX_ACTUAL_USD_MICROS, USD 1,000).
CREATE_FUNCTION = """
CREATE FUNCTION settle_operator_spend(p_job_id uuid, p_billed boolean, p_actual bigint)
RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_tenant uuid := NULLIF(current_setting('app.tenant_id', true), '')::uuid;
    v_provider text;
    v_reserved bigint;
BEGIN
    IF v_tenant IS NULL THEN
        RAISE EXCEPTION 'settle_operator_spend: no tenant bound';
    END IF;
    IF p_actual IS NOT NULL
       AND (NOT p_billed OR p_actual < 0 OR p_actual > 1000000000) THEN
        RAISE EXCEPTION 'settle_operator_spend: invalid actual cost';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.jobs AS j
        JOIN public.credit_reservations AS r
          ON r.tenant_id = j.tenant_id AND r.job_id = j.id
        WHERE j.id = p_job_id AND j.tenant_id = v_tenant
          AND j.state IN ('UNKNOWN', 'CANCELLED') AND r.state = 'HELD'
          -- An UNKNOWN job only once the worker has stopped: no unprocessed run event left.
          AND (j.state = 'CANCELLED' OR NOT EXISTS (
              SELECT 1 FROM public.outbox_events AS o
              WHERE o.tenant_id = j.tenant_id AND o.job_id = j.id
                AND o.event_type = 'job.run' AND o.processed_at IS NULL
          ))
    ) THEN
        RAISE EXCEPTION 'settle_operator_spend: job is not awaiting an operator';
    END IF;

    UPDATE public.jobs AS j
    SET provider_spend_state = CASE WHEN p_billed THEN 'COMMITTED' ELSE 'RELEASED' END
    WHERE j.id = p_job_id AND j.tenant_id = v_tenant AND j.provider_spend_state = 'RESERVED'
    RETURNING j.provider, COALESCE(j.provider_cost_estimate_usd_micros, 0)
    INTO v_provider, v_reserved;
    IF NOT FOUND THEN
        -- Nothing reserved for this job (never submitted, or already settled).
        RETURN false;
    END IF;

    UPDATE public.provider_spend AS s
    SET reserved_usd_micros = s.reserved_usd_micros - v_reserved,
        committed_usd_micros = s.committed_usd_micros
            + CASE WHEN p_billed THEN COALESCE(p_actual, v_reserved) ELSE 0 END,
        updated_at = now()
    WHERE s.provider = v_provider;
    RETURN true;
END
$$
"""


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("operator_sub", sa.String(length=128), nullable=True))
    op.add_column(
        TABLE,
        sa.Column(
            "operator_source",
            sa.Enum("script", "api", name="operatorsource", native_enum=False, length=32),
            server_default=SCRIPT_SOURCE,
            nullable=False,
        ),
    )
    # Role, table and constraint names are the constants above, never user input.
    op.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT {CHECK}"
        " CHECK (operator_source <> 'api' OR operator_sub IS NOT NULL) NOT VALID"
    )
    op.execute(f"GRANT INSERT ON {TABLE} TO {APP_ROLE}")
    op.execute(f"REVOKE SELECT, INSERT ON {TABLE} FROM {WORKER_ROLE}")

    op.execute(CREATE_FUNCTION)
    # A new function is executable by PUBLIC by default; only the API role may call this one.
    op.execute(f"REVOKE EXECUTE ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {APP_ROLE}")
    # Last and in its own transaction: VALIDATE takes a lighter lock than the add, and in the same
    # transaction it would keep the add's lock while it scans.
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE {TABLE} VALIDATE CONSTRAINT {CHECK}")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {FUNCTION}")
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {WORKER_ROLE}")
    op.execute(f"REVOKE INSERT ON {TABLE} FROM {APP_ROLE}")
    op.drop_constraint(op.f(CHECK), TABLE, type_="check")
    op.drop_column(TABLE, "operator_source")
    op.drop_column(TABLE, "operator_sub")
