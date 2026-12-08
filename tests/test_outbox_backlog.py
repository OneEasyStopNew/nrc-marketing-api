# outbox_backlog() (NRC-26): the number KEDA scales the connector worker on. A count across tenants
# that only marketing_worker may read, and nothing but a count.

import json
import re

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.db.session import bind_tenant
from app.services.assets import ASSET_GENERATED_EVENT
from app.services.jobs import RUN_EVENT
from app.workers.connector import EVENT_HANDLERS, run_once
from tests.conftest import (
    APP_ROLE,
    ROOT,
    AuthHeaders,
    FakeSink,
    ScriptedProvider,
    Sessions,
    World,
    _creative,
    _post_job,
    as_role,
)

# What the chart's ScaledObject runs (deploy/helm/nrc-marketing-api/templates/worker-keda.yaml).
BACKLOG = text("SELECT outbox_backlog(CAST(:types AS text[]))")
FUNCTION = "outbox_backlog(text[])"
CHART_VALUES = ROOT / "deploy" / "helm" / "nrc-marketing-api" / "values.yaml"


async def _backlog(sessions: Sessions, world: World, *event_types: str) -> int:
    # As the worker role, bound to tenant B: tenant A's events are invisible to it, yet counted.
    async with sessions() as db:
        await bind_tenant(db, world.b.tenant_id)
        count = await db.scalar(BACKLOG, {"types": list(event_types)})
    return int(count or 0)


def test_the_chart_scales_on_every_event_type_the_worker_leases() -> None:
    # A type the worker leases but KEDA doesn't count (validation.run, NRC-7) would never wake a
    # worker scaled to its minimum, so its jobs would wait.
    values = CHART_VALUES.read_text(encoding="utf-8")
    match = re.search(r"^ {4}eventTypes: (\[.*\])$", values, re.MULTILINE)

    assert match is not None
    assert sorted(json.loads(match.group(1))) == sorted(EVENT_HANDLERS)


async def test_backlog_counts_due_events_of_the_asked_types_across_tenants(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    for _ in range(2):
        assert (await _post_job(client, auth, world, creative_id)).status_code == 202

    assert await _backlog(sessions, world, RUN_EVENT) == 2
    assert await _backlog(sessions, world, ASSET_GENERATED_EVENT) == 0
    assert await _backlog(sessions, world) == 0


async def test_processed_and_backed_off_events_leave_the_backlog(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, creative_id)).status_code == 202
    waiting = ScriptedProvider()
    # Still running at the provider: the event goes back with a backoff (available_at later).
    waiting.pending_polls = 1
    await run_once(sessions, {"simulator": waiting}, FakeSink(), get_settings(), max_events=1)

    assert await _backlog(sessions, world, RUN_EVENT) == 0

    assert (await _post_job(client, auth, world, creative_id)).status_code == 202
    finished = await run_once(
        sessions, {"simulator": ScriptedProvider()}, FakeSink(), get_settings(), max_events=1
    )

    assert finished == 1
    assert await _backlog(sessions, world, RUN_EVENT) == 0
    # The finished job handed its asset on; that event is due now (no handler leases it yet).
    assert await _backlog(sessions, world, ASSET_GENERATED_EVENT) == 1


async def test_only_the_worker_role_may_read_the_backlog(connection: AsyncConnection) -> None:
    savepoint = await connection.begin_nested()
    await as_role(connection, APP_ROLE)
    with pytest.raises(DBAPIError, match="permission denied"):
        await connection.execute(BACKLOG, {"types": [RUN_EVENT]})
    await savepoint.rollback()


async def test_backlog_function_checklist(connection: AsyncConnection) -> None:
    # Same review list as the lease function: fixed search_path, worker-only EXECUTE, and a
    # number out, never rows.
    row = (
        await connection.execute(
            text(
                "SELECT p.proconfig, p.prosecdef, p.provolatile::text AS volatility,"
                " pg_get_function_result(p.oid) AS result,"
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
    # STABLE: reads only, so it can never lease or change an event.
    assert row.volatility == "s"
    assert row.result == "bigint"
    assert (row.app, row.worker) == (False, True)
    assert not any(entry.startswith("=") for entry in row.acl.split(","))
