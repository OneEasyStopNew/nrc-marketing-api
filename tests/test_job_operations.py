# Operator replay and settle of jobs that wait for an operator (NRC-6), and the audit trail.
#
# A job gets here UNKNOWN (the worker gave up: attempts exhausted) or CANCELLED with HELD credits
# (cancelled while the provider's outcome was unknown). Every scenario ends with
# assert_ledger_consistent. Images are SIMULATED. These drive the service as the API's role, the
# way the operator endpoints call it; tests/test_job_operator_api.py covers the HTTP layer.

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from app.core.config import get_settings
from app.core.errors import JobOperationNotAllowedError, NotFoundError
from app.models.enums import ExecutionState, JobOperationRefusal
from app.models.jobs import ReservationState, SpendState
from app.services.job_operations import OperatorIdentity, replay, settle
from app.services.providers.base import ProviderOutcomeUnknownError
from app.workers.connector import run_once
from tests.conftest import (
    APP_ROLE,
    WORKER_ROLE,
    AuthHeaders,
    FakeSink,
    RoleSession,
    ScriptedProvider,
    Sessions,
    World,
    _creative,
    _load,
    _post_job,
    _spend,
    as_role,
)
from tests.ledger import assert_ledger_consistent

# Under the $0.09 per-image cap (NRC-10), so jobs reach submit.
ESTIMATE_MICROS = 84_000
ACTUAL_MICROS = 81_000
OPERATOR = OperatorIdentity(sub="operator-a", username="operator-a-name")
REASON = "Checked with the provider: no request under this key."
AUDIT_QUERY = (
    "SELECT action, operator, operator_sub, operator_source, reason, job_state_before,"
    " job_state_after, reservation_state_before, reservation_state_after, outbox_event_id"
    " FROM job_operator_actions WHERE job_id = :j ORDER BY action"
)
AUDIT_INSERT = text(
    "INSERT INTO job_operator_actions (id, tenant_id, job_id, action, operator, operator_sub,"
    " operator_source, reason, job_state_before, job_state_after, reservation_state_before,"
    " reservation_state_after) VALUES (:id, :t, :j, 'replay', 'x', :sub, :source, 'x',"
    " 'UNKNOWN', 'UNKNOWN', 'HELD', 'HELD')"
)


@pytest.fixture
def api_sessions(connection: AsyncConnection) -> Sessions:
    # The API's sessions: marketing_app on the test's connection, as the operator endpoints use.
    return async_sessionmaker(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        sync_session_class=RoleSession,
        info={"role": APP_ROLE},
    )


@pytest.fixture
async def job_id(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> UUID:
    creative_id = await _creative(client, auth, world.a, sessions)
    response = await _post_job(client, auth, world, creative_id)
    assert response.status_code == 202
    return UUID(response.json()["job_id"])


def _priced() -> ScriptedProvider:
    # A price, so a wrong charge or release would show in provider_spend.
    provider = ScriptedProvider()
    provider.cost_usd = Decimal("0.084")
    return provider


async def _run(sessions: Sessions, provider: ScriptedProvider, sink: FakeSink) -> int:
    return await run_once(sessions, {"simulator": provider}, sink, get_settings())


async def _as_worker_in_tenant(connection: AsyncConnection, tenant_id: UUID) -> None:
    await as_role(connection, WORKER_ROLE)
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )


async def _unknown_with_event(
    sessions: Sessions, provider: ScriptedProvider, world: World, job_id: UUID
) -> None:
    # The submit's answer was lost: UNKNOWN, and the worker will retry (an event is pending).
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run(sessions, provider, FakeSink())
    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, reservation) == (ExecutionState.UNKNOWN, ReservationState.HELD)


async def _worker_gave_up(
    sessions: Sessions,
    connection: AsyncConnection,
    provider: ScriptedProvider,
    world: World,
    job_id: UUID,
) -> None:
    # UNKNOWN with no unprocessed event: the attempt cap was reached and the worker stopped.
    await _unknown_with_event(sessions, provider, world, job_id)
    await _as_worker_in_tenant(connection, world.a.tenant_id)
    await connection.execute(
        text(
            "UPDATE outbox_events SET failed_attempts = :n, processed_at = NULL,"
            " available_at = clock_timestamp() - interval '1 second'"
        ),
        {"n": get_settings().generation_max_attempts},
    )
    await _run(sessions, provider, FakeSink())
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.UNKNOWN
    assert await _pending_run_events(connection, world, job_id) == 0


async def _cancelled_with_held_credits(
    sessions: Sessions,
    connection: AsyncConnection,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    provider: ScriptedProvider,
    world: World,
    job_id: UUID,
) -> None:
    await _unknown_with_event(sessions, provider, world, job_id)
    response = await client.post(
        f"/v1/marketing/jobs/{job_id}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 202
    await _as_worker_in_tenant(connection, world.a.tenant_id)
    await connection.execute(
        text(
            "UPDATE outbox_events SET processed_at = NULL,"
            " available_at = clock_timestamp() - interval '1 second'"
        )
    )
    await _run(sessions, provider, FakeSink())
    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, "CANCELLED_OUTCOME_UNKNOWN")
    assert reservation is ReservationState.HELD


async def _pending_run_events(connection: AsyncConnection, world: World, job_id: UUID) -> int:
    await _as_worker_in_tenant(connection, world.a.tenant_id)
    count = await connection.scalar(
        text(
            "SELECT count(*) FROM outbox_events WHERE job_id = :j AND event_type = 'job.run'"
            " AND processed_at IS NULL"
        ),
        {"j": job_id},
    )
    return int(count or 0)


async def _as_app_in_tenant(connection: AsyncConnection, tenant_id: UUID) -> None:
    await as_role(connection, APP_ROLE)
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )


async def _audit(connection: AsyncConnection, tenant_id: UUID, job_id: UUID) -> list[Row[Any]]:
    await _as_app_in_tenant(connection, tenant_id)
    result = await connection.execute(
        text(AUDIT_QUERY),
        {"j": job_id},
    )
    return list(result.all())


async def _replay(sessions: Sessions, tenant_id: UUID, job_id: UUID, reason: str = REASON) -> UUID:
    # sessions: the API's (api_sessions); the worker role can no longer write audit rows.
    async with sessions() as db:
        action = await replay(
            db, tenant_id, job_id, operator=OPERATOR, reason=reason, settings=get_settings()
        )
    assert action.outbox_event_id is not None
    return action.outbox_event_id


async def _settle(
    sessions: Sessions,
    tenant_id: UUID,
    job_id: UUID,
    *,
    billed: bool,
    actual_usd_micros: int | None = None,
) -> None:
    async with sessions() as db:
        await settle(
            db,
            tenant_id,
            job_id,
            billed=billed,
            actual_usd_micros=actual_usd_micros,
            operator=OPERATOR,
            reason=REASON,
            settings=get_settings(),
        )


# ---- replay


async def test_replay_gives_the_stopped_job_a_new_run_event_and_reconciles_with_the_same_key(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _worker_gave_up(sessions, connection, provider, world, job_id)
    await connection.execute(text("UPDATE jobs SET deadline_at = now() - interval '1 hour'"))
    stopped, _ = await _load(sessions, world, job_id)
    key = str(stopped.provider_idempotency_key)
    assert provider.submits == {key: 1}

    event_id = await _replay(api_sessions, world.a.tenant_id, job_id)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, reservation) == (ExecutionState.UNKNOWN, ReservationState.HELD)
    longest_deadline = timedelta(seconds=get_settings().generation_deadline_seconds)
    assert job.deadline_at > datetime.now(UTC) + longest_deadline - timedelta(minutes=5)
    assert await _pending_run_events(connection, world, job_id) == 1
    [row] = await _audit(connection, world.a.tenant_id, job_id)
    assert tuple(row) == (
        "replay",
        OPERATOR.username,
        OPERATOR.sub,
        "api",
        REASON,
        "UNKNOWN",
        "UNKNOWN",
        "HELD",
        "HELD",
        event_id,
    )

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    # The same key again: the provider returns the original request, so there is one charge.
    assert provider.submits == {key: 2}
    assert job.state is ExecutionState.SUCCEEDED
    assert reservation is ReservationState.COMMITTED
    assert len(sink.stored) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_replay_is_refused_while_the_worker_still_has_a_run_event(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    provider = _priced()
    await _unknown_with_event(sessions, provider, world, job_id)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as refused:
        await _replay(api_sessions, world.a.tenant_id, job_id)

    assert refused.value.details == {"state": "UNKNOWN", "reason": "RUN_EVENT_PENDING"}
    assert await _audit(connection, world.a.tenant_id, job_id) == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_replay_is_refused_for_a_job_that_is_not_unknown(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as queued:
        await _replay(api_sessions, world.a.tenant_id, job_id)

    assert queued.value.details == {"state": "QUEUED", "reason": JobOperationRefusal.NOT_UNKNOWN}
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_replay_is_refused_for_a_finished_job(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _run(sessions, _priced(), FakeSink())

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as finished:
        await _replay(api_sessions, world.a.tenant_id, job_id)

    assert finished.value.details == {
        "state": "SUCCEEDED",
        "reason": JobOperationRefusal.JOB_FINISHED,
    }
    assert await _audit(connection, world.a.tenant_id, job_id) == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_replay_and_settle_do_not_see_another_tenants_job(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    provider = _priced()
    await _worker_gave_up(sessions, connection, provider, world, job_id)

    with pytest.raises(NotFoundError, match="Job not found"):
        await _replay(api_sessions, world.b.tenant_id, job_id)
    with pytest.raises(NotFoundError, match="Job not found"):
        await _settle(api_sessions, world.b.tenant_id, job_id, billed=False)
    with pytest.raises(NotFoundError, match="Job not found"):
        await _replay(api_sessions, world.a.tenant_id, uuid4())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, reservation) == (ExecutionState.UNKNOWN, ReservationState.HELD)
    assert await _audit(connection, world.a.tenant_id, job_id) == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


# ---- settle


@pytest.mark.parametrize(
    ("billed", "actual", "code", "reservation_after", "spend_delta"),
    [
        (True, ACTUAL_MICROS, "OPERATOR_SETTLED_BILLED", ReservationState.COMMITTED, ACTUAL_MICROS),
        (True, None, "OPERATOR_SETTLED_BILLED", ReservationState.COMMITTED, ESTIMATE_MICROS),
        (False, None, "OPERATOR_SETTLED_NOT_BILLED", ReservationState.RELEASED, 0),
    ],
)
async def test_settle_ends_an_unknown_job_as_failed_and_settles_credits_and_spend_once(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    billed: bool,
    actual: int | None,
    code: str,
    reservation_after: ReservationState,
    spend_delta: int,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)

    await _settle(api_sessions, world.a.tenant_id, job_id, billed=billed, actual_usd_micros=actual)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, code)
    assert job.failure_message
    assert job.completed_at is not None
    assert job.provider_cost_actual_usd_micros == actual
    assert reservation is reservation_after
    assert job.provider_spend_state is (SpendState.COMMITTED if billed else SpendState.RELEASED)
    reserved, committed = spend_before
    assert await _spend(connection) == (reserved, committed + spend_delta)
    [row] = await _audit(connection, world.a.tenant_id, job_id)
    assert tuple(row) == (
        "settle_billed" if billed else "settle_not_billed",
        OPERATOR.username,
        OPERATOR.sub,
        "api",
        REASON,
        "UNKNOWN",
        "FAILED",
        "HELD",
        reservation_after.value,
        None,
    )
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


@pytest.mark.parametrize(
    ("billed", "actual", "reservation_after", "spend_delta"),
    [
        (True, ACTUAL_MICROS, ReservationState.COMMITTED, ACTUAL_MICROS),
        (False, None, ReservationState.RELEASED, 0),
    ],
)
async def test_settle_keeps_a_cancelled_job_cancelled_and_settles_its_held_credits(
    api_sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    billed: bool,
    actual: int | None,
    reservation_after: ReservationState,
    spend_delta: int,
) -> None:
    spend_before = await _spend(connection)
    await _cancelled_with_held_credits(sessions, connection, client, auth, _priced(), world, job_id)

    await _settle(api_sessions, world.a.tenant_id, job_id, billed=billed, actual_usd_micros=actual)

    job, reservation = await _load(sessions, world, job_id)
    # A terminal state never changes; the code still says it was cancelled with the outcome unknown.
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, "CANCELLED_OUTCOME_UNKNOWN")
    assert reservation is reservation_after
    assert job.provider_cost_actual_usd_micros == actual
    reserved, committed = spend_before
    assert await _spend(connection) == (reserved, committed + spend_delta)
    [row] = await _audit(connection, world.a.tenant_id, job_id)
    assert (row.job_state_before, row.job_state_after) == ("CANCELLED", "CANCELLED")
    assert (row.reservation_state_before, row.reservation_state_after) == (
        "HELD",
        reservation_after.value,
    )
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_a_second_settle_is_refused_and_changes_nothing(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    await _settle(
        api_sessions, world.a.tenant_id, job_id, billed=True, actual_usd_micros=ACTUAL_MICROS
    )
    after_first = await _spend(connection)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as second:
        await _settle(api_sessions, world.a.tenant_id, job_id, billed=False)

    assert second.value.details == {"state": "FAILED", "reason": JobOperationRefusal.JOB_FINISHED}
    assert await _spend(connection) == after_first
    assert len(await _audit(connection, world.a.tenant_id, job_id)) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_a_second_settle_of_a_cancelled_job_finds_nothing_held(
    api_sessions: Sessions,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _cancelled_with_held_credits(sessions, connection, client, auth, _priced(), world, job_id)
    await _settle(api_sessions, world.a.tenant_id, job_id, billed=False)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as second:
        await _settle(api_sessions, world.a.tenant_id, job_id, billed=True)

    assert second.value.details == {
        "state": "CANCELLED",
        "reason": JobOperationRefusal.NOTHING_HELD,
    }
    assert len(await _audit(connection, world.a.tenant_id, job_id)) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_settle_is_refused_while_the_worker_still_has_a_run_event(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _unknown_with_event(sessions, _priced(), world, job_id)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as refused:
        await _settle(api_sessions, world.a.tenant_id, job_id, billed=False)

    assert refused.value.details == {"state": "UNKNOWN", "reason": "RUN_EVENT_PENDING"}
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_settle_is_refused_for_a_job_the_worker_is_still_running(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as queued:
        await _settle(api_sessions, world.a.tenant_id, job_id, billed=False)

    assert queued.value.details == {
        "state": "QUEUED",
        "reason": JobOperationRefusal.NOT_AWAITING_OPERATOR,
    }
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


@pytest.mark.parametrize(("billed", "actual"), [(True, -1), (False, 0), (False, ACTUAL_MICROS)])
async def test_settle_refuses_an_actual_cost_that_is_negative_or_not_billed(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    billed: bool,
    actual: int,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)

    with pytest.raises(JobOperationNotAllowedError, match="not allowed") as refused:
        await _settle(
            api_sessions, world.a.tenant_id, job_id, billed=billed, actual_usd_micros=actual
        )

    assert refused.value.details == {
        "state": None,
        "reason": JobOperationRefusal.INVALID_ACTUAL_COST,
    }
    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, reservation) == (ExecutionState.UNKNOWN, ReservationState.HELD)
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


# ---- audit table


async def test_one_tenant_cannot_read_or_write_another_tenants_audit_rows(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    await _replay(api_sessions, world.a.tenant_id, job_id)
    assert len(await _audit(connection, world.a.tenant_id, job_id)) == 1

    assert await _audit(connection, world.b.tenant_id, job_id) == []
    savepoint = await connection.begin_nested()
    await _as_app_in_tenant(connection, world.b.tenant_id)
    with pytest.raises(DBAPIError, match="row-level security"):
        await connection.execute(
            AUDIT_INSERT,
            {"id": uuid4(), "t": world.a.tenant_id, "j": job_id, "sub": "x", "source": "api"},
        )
    await savepoint.rollback()
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


@pytest.mark.parametrize(
    ("role", "expected"),
    # The API writes the rows (operator endpoints); the worker has no use for them.
    [(APP_ROLE, {"SELECT", "INSERT"}), (WORKER_ROLE, set())],
)
async def test_audit_table_grants_only_what_each_role_uses(
    connection: AsyncConnection, role: str, expected: set[str]
) -> None:
    rows = await connection.execute(
        text(
            "SELECT privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'job_operator_actions' AND grantee = :role"
        ),
        {"role": role},
    )

    assert {row.privilege_type for row in rows} == expected


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT count(*) FROM job_operator_actions",
        "INSERT INTO job_operator_actions (id, tenant_id, job_id, action, operator, reason,"
        " job_state_before, job_state_after, reservation_state_before, reservation_state_after)"
        " VALUES (gen_random_uuid(), current_setting('app.tenant_id')::uuid, gen_random_uuid(),"
        " 'replay', 'x', 'x', 'UNKNOWN', 'UNKNOWN', 'HELD', 'HELD')",
    ],
)
async def test_worker_role_can_neither_read_nor_record_an_operator_action(
    world: World, connection: AsyncConnection, statement: str
) -> None:
    # A worker login (or anyone holding WORKER_DATABASE_URL) can no longer record an action
    # under a self-declared name, as the removed operator script did.
    savepoint = await connection.begin_nested()
    await _as_worker_in_tenant(connection, world.a.tenant_id)
    with pytest.raises(DBAPIError, match="permission denied for table job_operator_actions"):
        await connection.execute(text(statement))
    await savepoint.rollback()


async def test_an_api_action_without_the_callers_subject_is_rejected(
    job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    savepoint = await connection.begin_nested()
    await _as_app_in_tenant(connection, world.a.tenant_id)
    with pytest.raises(DBAPIError, match="ck_job_operator_actions_api_action_has_sub"):
        await connection.execute(
            AUDIT_INSERT,
            {"id": uuid4(), "t": world.a.tenant_id, "j": job_id, "sub": None, "source": "api"},
        )
    await savepoint.rollback()

    assert await _audit(connection, world.a.tenant_id, job_id) == []


@pytest.mark.parametrize("role", [APP_ROLE, WORKER_ROLE])
@pytest.mark.parametrize(
    "statement",
    ["UPDATE job_operator_actions SET reason = 'changed'", "DELETE FROM job_operator_actions"],
)
async def test_neither_role_can_change_or_delete_an_audit_row(
    api_sessions: Sessions,
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    role: str,
    statement: str,
) -> None:
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    await _replay(api_sessions, world.a.tenant_id, job_id)

    savepoint = await connection.begin_nested()
    await as_role(connection, role)
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    with pytest.raises(DBAPIError, match="permission denied"):
        await connection.execute(text(statement))
    await savepoint.rollback()

    assert len(await _audit(connection, world.a.tenant_id, job_id)) == 1


# ---- settle_operator_spend(): how the API role settles provider spend


SETTLE_SPEND = text("SELECT settle_operator_spend(:j, :billed, :actual)")


async def _settle_spend(
    connection: AsyncConnection, job_id: UUID, *, billed: bool, actual: int | None = None
) -> bool:
    return bool(
        await connection.scalar(SETTLE_SPEND, {"j": job_id, "billed": billed, "actual": actual})
    )


async def test_spend_function_settles_a_held_job_once_as_the_api_role(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    reserved, committed = await _spend(connection)
    await _as_app_in_tenant(connection, world.a.tenant_id)

    first = await _settle_spend(connection, job_id, billed=True, actual=ACTUAL_MICROS)
    # Same transaction, job and credits not moved yet: the spend is not settled twice.
    second = await _settle_spend(connection, job_id, billed=True, actual=ACTUAL_MICROS)

    assert (first, second) == (True, False)
    assert await _spend(connection) == (reserved - ESTIMATE_MICROS, committed + ACTUAL_MICROS)
    job, _ = await _load(sessions, world, job_id)
    assert job.provider_spend_state is SpendState.COMMITTED


async def test_the_worker_role_cannot_call_the_spend_function(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)

    savepoint = await connection.begin_nested()
    await _as_worker_in_tenant(connection, world.a.tenant_id)
    with pytest.raises(DBAPIError, match="permission denied for function settle_operator_spend"):
        await _settle_spend(connection, job_id, billed=False)
    await savepoint.rollback()


@pytest.mark.parametrize(
    ("case", "billed", "actual", "message"),
    [
        ("other tenant", False, None, "job is not awaiting an operator"),
        ("still queued", False, None, "job is not awaiting an operator"),
        ("worker still running", False, None, "job is not awaiting an operator"),
        ("no tenant", False, None, "no tenant bound"),
        ("cost unbilled", False, 0, "invalid actual cost"),
        ("cost negative", True, -1, "invalid actual cost"),
        ("cost over the bound", True, 1_000_000_001, "invalid actual cost"),
    ],
)
async def test_spend_function_refuses_anything_but_one_held_job_of_the_bound_tenant(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    case: str,
    billed: bool,
    actual: int | None,
    message: str,
) -> None:
    if case == "worker still running":
        # UNKNOWN with credits HELD, but the worker will reconcile: a run event is pending.
        await _unknown_with_event(sessions, _priced(), world, job_id)
    elif case != "still queued":
        await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    spend_before = await _spend(connection)
    tenant = world.b.tenant_id if case == "other tenant" else world.a.tenant_id

    savepoint = await connection.begin_nested()
    await _as_app_in_tenant(connection, tenant)
    if case == "no tenant":
        await connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    with pytest.raises(DBAPIError, match=message):
        await _settle_spend(connection, job_id, billed=billed, actual=actual)
    await savepoint.rollback()

    assert await _spend(connection) == spend_before


async def test_spend_function_accepts_an_actual_cost_at_the_bound(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _worker_gave_up(sessions, connection, _priced(), world, job_id)
    _, committed = await _spend(connection)
    await _as_app_in_tenant(connection, world.a.tenant_id)

    assert await _settle_spend(connection, job_id, billed=True, actual=1_000_000_000)
    assert (await _spend(connection))[1] == committed + 1_000_000_000
