# Tenant isolation of the tables behind one-click text validation (NRC-7): text_validation_sets and
# text_suggestions. The API-level 404 of another tenant is in test_text_sets.py; these tests go to
# the database, as each role, so the row level security policy itself is what is under test.

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.services.providers.text_judge import SimulatedTextJudge
from app.services.validations import VALIDATION_JOB_KINDS, VALIDATION_RUN_EVENT
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from tests.conftest import (
    APP_ROLE,
    WORKER_ROLE,
    AuthHeaders,
    Sessions,
    World,
    as_role,
    as_tenant_owner,
    bind_test_tenant,
)

API = "/v1/marketing"
TABLES = ("text_validation_sets", "text_suggestions")
ROLES = (APP_ROLE, WORKER_ROLE)


async def _set_of_tenant_a(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> UUID:
    # A real creative of tenant A, a text set on it and the suggestions of that set, written as
    # the owner with tenant A bound.
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": "Adults with high blood pressure at home.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    creative: dict[str, Any] = response.json()
    set_id = uuid4()
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "INSERT INTO text_validation_sets "
                "(id, tenant_id, creative_id, creative_version, field_runs, created_by) "
                "VALUES (:id, :tenant, :creative, 1, '{}'::jsonb, 'creator-a')"
            ),
            {"id": set_id, "tenant": world.a.tenant_id, "creative": UUID(creative["id"])},
        )
        await connection.execute(
            text(
                "INSERT INTO text_suggestions (id, tenant_id, state, result) "
                "VALUES (:id, :tenant, 'READY', '{}'::jsonb)"
            ),
            {"id": set_id, "tenant": world.a.tenant_id},
        )
    return set_id


async def _count(connection: AsyncConnection, role: str, tenant: UUID, table: str) -> int:
    # Switches role and tenant inside a savepoint, so nothing leaks into the next check.
    savepoint = await connection.begin_nested()
    try:
        await as_role(connection, role)
        await bind_test_tenant(connection, tenant)
        # The table name is one of this module's two constants, never input.
        found = await connection.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
        return int(found or 0)
    finally:
        await savepoint.rollback()


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("role", ROLES)
async def test_text_set_rows_are_invisible_to_another_tenant(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    role: str,
    table: str,
) -> None:
    await _set_of_tenant_a(client, auth, world, connection)

    own = await _count(connection, role, world.a.tenant_id, table)
    other = await _count(connection, role, world.b.tenant_id, table)

    # The control: the row is really there for its own tenant, so the 0 means hidden, not absent.
    assert (own, other) == (1, 0)


@pytest.mark.parametrize(
    ("role", "statement"),
    [
        (
            APP_ROLE,
            "INSERT INTO text_validation_sets "
            "(id, tenant_id, creative_id, creative_version, field_runs, created_by) "
            "VALUES (gen_random_uuid(), :other, :creative, 1, '{}'::jsonb, 'x')",
        ),
        (
            WORKER_ROLE,
            "INSERT INTO text_suggestions (id, tenant_id, state, result) "
            "VALUES (:set_id, :other, 'READY', '{}'::jsonb)",
        ),
    ],
)
async def test_another_tenant_cannot_write_text_set_rows_for_this_tenant(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    role: str,
    statement: str,
) -> None:
    set_id = await _set_of_tenant_a(client, auth, world, connection)
    creative_id = await connection.scalar(
        text("SELECT creative_id FROM text_validation_sets WHERE id = :id"), {"id": set_id}
    )

    # Bound to tenant B, a row that names tenant A is refused by the policy's WITH CHECK.
    savepoint = await connection.begin_nested()
    await as_role(connection, role)
    await bind_test_tenant(connection, world.b.tenant_id)
    with pytest.raises(DBAPIError, match="row-level security policy"):
        await connection.execute(
            text(statement),
            {"other": world.a.tenant_id, "creative": creative_id, "set_id": set_id},
        )
    await savepoint.rollback()


@pytest.mark.parametrize("table", TABLES)
async def test_text_set_tables_force_row_level_security(
    connection: AsyncConnection, table: str
) -> None:
    flags = (
        await connection.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": table},
        )
    ).one()
    policies = await connection.scalar(
        text(
            "SELECT count(*) FROM pg_policies WHERE tablename = :t "
            "AND policyname = 'tenant_isolation' AND qual LIKE '%app.tenant_id%' "
            "AND with_check LIKE '%app.tenant_id%'"
        ),
        {"t": table},
    )

    assert (flags[0], flags[1], policies) == (True, True, 1)


@pytest.fixture
def model_on() -> Iterator[None]:
    # Text sets are queued only with the model check on. The env is restored before the cache is
    # cleared, so later tests never see these settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("model_on")
async def test_the_services_write_text_set_rows_for_the_callers_tenant(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    # The policies refuse a wrong tenant; this shows the services name the right one, for the
    # API's insert of the set and for the worker's insert of its suggestions.
    created = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": "Adults with high blood pressure at home.",
            "caption": "Learn about a research study. Taking part is voluntary.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert created.status_code == 201, created.text
    accepted = await client.post(
        f"{API}/validations/text-sets",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": created.json()["id"], "creative_version": 1},
    )
    assert accepted.status_code == 202, accepted.text
    handler = ValidationJobHandler(judge=SimulatedTextJudge())
    while await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(VALIDATION_JOB_KINDS, handler))
        },
    ):
        pass

    for table in TABLES:
        # The table name is one of this module's two constants, never input.
        tenants = (
            await connection.execute(text(f"SELECT DISTINCT tenant_id FROM {table}"))  # noqa: S608
        ).scalars()
        assert set(tenants) == {world.a.tenant_id}, table
