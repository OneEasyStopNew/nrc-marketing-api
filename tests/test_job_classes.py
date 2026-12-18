# Job-class concurrency caps on the connector worker's leases (NRC-6).
#
# lease_outbox_event_capped() is tested with domain event types (no job row needed): it filters
# by event type only. run_once is tested with real jobs and recording handlers on the real
# event types, because the worker joins each event to its job.

import asyncio
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.services.alert_emails import ALERT_EMAIL_EVENT
from app.services.analytics.exports import EXPORT_EVENT
from app.services.jobs import RUN_EVENT
from app.services.publications import PUBLICATION_EVENT
from app.services.validations import VALIDATION_RUN_EVENT
from app.workers.common import WorkerConfigError
from app.workers.connector import LeasedEvent, Step, build_worker_handlers, run_once
from app.workers.job_classes import EVENT_CLASSES, ClassTurns, JobClass, class_cap, classes_for
from tests.conftest import (
    APP_ROLE,
    WORKER_ROLE,
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    World,
    _creative,
    _post_job,
    as_role,
    bind_test_tenant,
)

LEASE = "SELECT * FROM lease_outbox_event_capped(:owner, 60, :types, :cap, :key)"
FUNCTION = "lease_outbox_event_capped(text, integer, text[], integer, text)"


def _types() -> tuple[str, str]:
    # Two domain event types of their own, so no other row in the database is counted.
    tag = uuid4().hex[:8]
    return f"study.cap_{tag}_a", f"study.cap_{tag}_b"


async def _add_event(
    conn: AsyncConnection,
    tenant: UUID,
    event_type: str,
    *,
    job_id: UUID | None = None,
    age_seconds: int = 0,
    lease: str | None = None,
) -> UUID:
    # lease: None (never leased), "live" (held by a worker now) or "expired"; as seconds from now.
    lease_in = {None: None, "live": 60, "expired": -1}[lease]
    event_id = uuid4()
    await bind_test_tenant(conn, tenant)
    await conn.execute(
        text(
            "INSERT INTO outbox_events (id, tenant_id, job_id, event_type, payload, attempts,"
            " available_at, leased_until) VALUES (:id, :t, :j, :type, '{}', 0,"
            " clock_timestamp() - make_interval(secs => :age),"
            " clock_timestamp() + make_interval(secs => CAST(:lease_in AS integer)))"
        ),
        {
            "id": event_id,
            "t": tenant,
            "j": job_id,
            "type": event_type,
            "age": age_seconds,
            "lease_in": lease_in,
        },
    )
    return event_id


async def _lease(
    conn: AsyncConnection, types: tuple[str, ...], cap: int, key: str, owner: str = "w1"
) -> list[Row[Any]]:
    rows = await conn.execute(
        text(LEASE), {"owner": owner, "types": list(types), "cap": cap, "key": key}
    )
    return list(rows.all())


# ---- the lease function


async def test_below_the_cap_the_oldest_due_event_is_leased(
    connection: AsyncConnection, world: World
) -> None:
    kind, _ = _types()
    older = await _add_event(connection, world.a.tenant_id, kind, age_seconds=30)
    await _add_event(connection, world.a.tenant_id, kind, age_seconds=10)
    await as_role(connection, WORKER_ROLE)

    leased = await _lease(connection, (kind,), cap=2, key=kind)

    assert [row.event_id for row in leased] == [older]


@pytest.mark.parametrize("cap", [1, 2])
async def test_a_class_at_its_cap_leases_nothing_while_another_class_still_leases(
    connection: AsyncConnection, world: World, cap: int
) -> None:
    capped, other = _types()
    for _ in range(cap):
        await _add_event(connection, world.a.tenant_id, capped, lease="live")
    await _add_event(connection, world.a.tenant_id, capped, age_seconds=5)
    waiting = await _add_event(connection, world.a.tenant_id, other, age_seconds=1)
    await as_role(connection, WORKER_ROLE)

    at_cap = await _lease(connection, (capped,), cap=cap, key=capped)
    below = await _lease(connection, (other,), cap=cap, key=other)

    assert at_cap == []
    assert [row.event_id for row in below] == [waiting]


async def test_one_below_the_cap_still_leases(connection: AsyncConnection, world: World) -> None:
    kind, _ = _types()
    await _add_event(connection, world.a.tenant_id, kind, lease="live")
    due = await _add_event(connection, world.a.tenant_id, kind, age_seconds=5)
    await as_role(connection, WORKER_ROLE)

    assert [row.event_id for row in await _lease(connection, (kind,), cap=2, key=kind)] == [due]


async def test_an_expired_lease_frees_its_slot_and_counts_a_failed_attempt(
    connection: AsyncConnection, world: World
) -> None:
    kind, _ = _types()
    crashed = await _add_event(connection, world.a.tenant_id, kind, age_seconds=30, lease="expired")
    await as_role(connection, WORKER_ROLE)

    leased = await _lease(connection, (kind,), cap=1, key=kind)

    assert [row.event_id for row in leased] == [crashed]
    failed = await connection.scalar(
        text("SELECT failed_attempts FROM outbox_events WHERE id = :id"), {"id": crashed}
    )
    assert failed == 1


async def test_a_processed_event_does_not_count(connection: AsyncConnection, world: World) -> None:
    kind, _ = _types()
    done = await _add_event(connection, world.a.tenant_id, kind, lease="live")
    await connection.execute(
        text("UPDATE outbox_events SET processed_at = now() WHERE id = :id"), {"id": done}
    )
    due = await _add_event(connection, world.a.tenant_id, kind, age_seconds=5)
    await as_role(connection, WORKER_ROLE)

    assert [row.event_id for row in await _lease(connection, (kind,), cap=1, key=kind)] == [due]


async def test_nothing_due_leases_nothing(connection: AsyncConnection, world: World) -> None:
    kind, _ = _types()
    await _add_event(connection, world.a.tenant_id, kind, age_seconds=-60)  # due in a minute
    await as_role(connection, WORKER_ROLE)

    assert await _lease(connection, (kind,), cap=4, key=kind) == []


async def test_only_the_worker_role_may_call_the_capped_lease(
    connection: AsyncConnection,
) -> None:
    row = (
        await connection.execute(
            text(
                "SELECT p.proconfig, p.prosecdef, pg_get_function_result(p.oid) AS result,"
                " has_function_privilege('marketing_app', p.oid, 'EXECUTE') AS app,"
                " has_function_privilege('marketing_worker', p.oid, 'EXECUTE') AS worker,"
                " coalesce(array_to_string(p.proacl, ','), '') AS acl"
                " FROM pg_proc AS p WHERE p.oid = CAST(:f AS regprocedure)"
            ),
            {"f": FUNCTION},
        )
    ).one()

    assert row.proconfig == ["search_path=pg_catalog, public, pg_temp"]
    assert row.prosecdef
    assert row.result == "TABLE(event_id uuid, tenant_id uuid, job_id uuid, event_type text)"
    assert (row.app, row.worker) == (False, True)
    assert not any(entry.startswith("=") for entry in row.acl.split(","))


async def test_the_api_role_is_refused_the_capped_lease(connection: AsyncConnection) -> None:
    await as_role(connection, APP_ROLE)
    with pytest.raises(DBAPIError, match="permission denied for function"):
        await _lease(connection, ("study.x",), cap=1, key="study.x")


async def test_two_workers_racing_for_the_last_slot_lease_one_event(
    committed_tenant: SeededTenant, test_env: IntegrationEnv
) -> None:
    # Separate connections on committed rows: the first holds the class lock in its open lease
    # transaction; the second must wait for it and then see the slot taken.
    kind, _ = _types()
    owner = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    worker = create_async_engine(
        test_env.test_worker_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with owner.begin() as conn:
            for age in (20, 10):
                await _add_event(conn, committed_tenant.tenant_id, kind, age_seconds=age)
        async with worker.connect() as first, worker.connect() as second:
            # Each connection's statements run in one open transaction until its commit below.
            first_leased = await _lease(first, (kind,), cap=1, key=kind, owner="w1")
            second_pid = await second.scalar(text("SELECT pg_backend_pid()"))
            racing = asyncio.create_task(_lease(second, (kind,), cap=1, key=kind, owner="w2"))
            await _wait_for_advisory_waiter(owner, second_pid)
            await first.commit()
            second_leased = await racing
            await second.commit()
        assert (len(first_leased), second_leased) == (1, [])
    finally:
        async with owner.begin() as conn:
            await conn.execute(text("DELETE FROM outbox_events WHERE event_type = :k"), {"k": kind})
        await owner.dispose()
        await worker.dispose()


async def _wait_for_advisory_waiter(engine: Any, pid: int | None) -> None:
    # Until the second worker waits on the class lock, bounded (no fixed sleep).
    async with asyncio.timeout(10):
        while True:
            async with engine.connect() as conn:
                waiting = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks WHERE pid = :pid"
                        " AND locktype = 'advisory' AND NOT granted"
                    ),
                    {"pid": pid},
                )
            if waiting:
                return
            await asyncio.sleep(0.02)


# ---- classes and settings


async def test_every_job_class_has_a_cap_and_every_handled_event_a_class() -> None:
    settings = get_settings()
    assert {job_class: class_cap(settings, job_class) for job_class in JobClass} == {
        JobClass.GENERATION: 4,
        JobClass.VALIDATION: 8,
        JobClass.PUBLICATION: 4,
        JobClass.ANALYTICS_EXPORT: 2,
        JobClass.ALERT_EMAIL: 1,
    }
    # The map the running worker builds, so a type added there without a class fails here.
    async with httpx.AsyncClient() as http:
        handlers = build_worker_handlers(settings, http)
    assert set(classes_for(handlers)) == {
        (JobClass.GENERATION, (RUN_EVENT,)),
        (JobClass.VALIDATION, (VALIDATION_RUN_EVENT,)),
        (JobClass.PUBLICATION, (PUBLICATION_EVENT,)),
        (JobClass.ANALYTICS_EXPORT, (EXPORT_EVENT,)),
        (JobClass.ALERT_EMAIL, (ALERT_EMAIL_EVENT,)),
    }
    assert set(EVENT_CLASSES) == {
        RUN_EVENT,
        VALIDATION_RUN_EVENT,
        PUBLICATION_EVENT,
        EXPORT_EVENT,
        ALERT_EMAIL_EVENT,
    }


def test_an_event_type_without_a_class_is_refused() -> None:
    with pytest.raises(WorkerConfigError, match=r"without a job class: analytics\.export"):
        classes_for([RUN_EVENT, "analytics.export"])


# ---- run_once


class Recorder:
    # Records the event types it handled, in order, and finishes each event.

    def __init__(self, seen: list[str]) -> None:
        self.seen = seen

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        self.seen.append(event.event_type)
        return None

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        raise AssertionError("not expected")


@pytest.fixture
def seen() -> list[str]:
    return []


@pytest.fixture
def recorders(seen: list[str]) -> dict[str, Recorder]:
    recorder = Recorder(seen)
    return {RUN_EVENT: recorder, VALIDATION_RUN_EVENT: recorder}


async def _generation_job(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> UUID:
    # A generation job with its run event pending; making its creative also runs (and finishes)
    # the brief's validation job.
    creative_id = await _creative(client, auth, world.a, sessions)
    accepted = await _post_job(client, auth, world, creative_id)
    assert accepted.status_code == 202
    return UUID(accepted.json()["job_id"])


async def _validation_job(connection: AsyncConnection, world: World) -> UUID:
    await bind_test_tenant(connection, world.a.tenant_id)
    job = await connection.scalar(
        text(
            "SELECT id FROM jobs WHERE tenant_id = :t AND kind <> 'image_generation'"
            " ORDER BY created_at LIMIT 1"
        ),
        {"t": world.a.tenant_id},
    )
    assert job is not None
    return UUID(str(job))


async def test_a_validation_backlog_does_not_hold_up_generation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    recorders: dict[str, Recorder],
    seen: list[str],
) -> None:
    await _generation_job(client, auth, world, sessions)
    validation = await _validation_job(connection, world)
    # Five validation events, all older than the generation job's own run event: leasing the
    # oldest due event first would take two validations.
    for age in range(10, 15):
        await _add_event(
            connection, world.a.tenant_id, VALIDATION_RUN_EVENT, job_id=validation, age_seconds=age
        )

    leased = await run_once(
        sessions, {}, None, get_settings(), event_handlers=recorders, max_events=2
    )

    assert (leased, sorted(seen)) == (2, sorted([RUN_EVENT, VALIDATION_RUN_EVENT]))


async def test_one_event_per_run_still_serves_every_class_in_turn(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    recorders: dict[str, Recorder],
    seen: list[str],
) -> None:
    # WORKER_MAX_EVENTS_PER_RUN=1 and a generation backlog: the loop's turns carry on between
    # calls, so the second call serves validation instead of starting at generation again.
    generation = await _generation_job(client, auth, world, sessions)
    validation = await _validation_job(connection, world)
    await _add_event(connection, world.a.tenant_id, RUN_EVENT, job_id=generation, age_seconds=9)
    await _add_event(
        connection, world.a.tenant_id, VALIDATION_RUN_EVENT, job_id=validation, age_seconds=1
    )
    turns = ClassTurns()

    for _ in range(2):
        await run_once(
            sessions, {}, None, get_settings(), event_handlers=recorders, max_events=1, turns=turns
        )

    assert seen == [RUN_EVENT, VALIDATION_RUN_EVENT]


async def test_a_class_at_its_cap_is_skipped_and_the_other_class_runs(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    recorders: dict[str, Recorder],
    seen: list[str],
) -> None:
    generation = await _generation_job(client, auth, world, sessions)
    validation = await _validation_job(connection, world)
    # Another worker holds a live generation lease; the cap is one.
    await _add_event(connection, world.a.tenant_id, RUN_EVENT, job_id=generation, lease="live")
    await _add_event(
        connection, world.a.tenant_id, VALIDATION_RUN_EVENT, job_id=validation, age_seconds=1
    )
    settings = get_settings().model_copy(update={"generation_max_concurrent_events": 1})

    leased = await run_once(sessions, {}, None, settings, event_handlers=recorders)

    assert (leased, seen) == (1, [VALIDATION_RUN_EVENT])
    pending = await connection.scalar(
        text(
            "SELECT count(*) FROM outbox_events WHERE job_id = :j AND event_type = :t"
            " AND processed_at IS NULL AND leased_until IS NULL"
        ),
        {"j": generation, "t": RUN_EVENT},
    )
    assert pending == 1


async def test_run_once_refuses_handlers_without_a_class(sessions: Sessions) -> None:
    with pytest.raises(WorkerConfigError, match=r"without a job class: study\.changed"):
        await run_once(
            sessions,
            {},
            None,
            get_settings(),
            event_handlers={"study.changed": Recorder([])},
        )
