# The alert email tables and columns (NRC-100): who may read and write the recipients, the new
# queued-at columns, the outbox event type that has no job, and the migration that adds them
# (existing alerts filled, a downgrade that refuses to drop addresses). Everything here is
# synthetic.

import asyncio
import importlib.util
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import ModuleType
from typing import Final
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.jobs import JOB_ID_UNLESS_DOMAIN_EVENT
from tests.conftest import (
    ROOT,
    IntegrationEnv,
    World,
    as_role,
    as_tenant_owner,
    bind_test_tenant,
    owner_sql,
)

APP_ROLE: Final = "marketing_app"
WORKER_ROLE: Final = "marketing_worker"
REVISION: Final = "6793b6588dec"
PREVIOUS_REVISION: Final = "a4c9e2f17b30"
MIGRATION_FILE: Final = "20261217_6793b6588dec_alert_emails.py"
OUTBOX_CHECK: Final = "ck_outbox_events_job_id_unless_domain_event"
SCRATCH_SUFFIX: Final = "_alert_emails"
KIND: Final = "META_AD_DISAPPROVED"
ALERT_EMAIL_EVENT: Final = "alert_email.send"
INSERT_RECIPIENT: Final = (
    "INSERT INTO alert_recipients (tenant_id, email, created_by) VALUES (:t, :email, 'ops')"
)
INSERT_SOCIAL_SET: Final = (
    "INSERT INTO social_sets (id, tenant_id, name, name_key, created_by)"
    " VALUES (:id, :t, 'Synthetic set', :key, 'admin')"
)
INSERT_ALERT: Final = (
    "INSERT INTO policy_alerts (id, tenant_id, social_set_id, ad_account_id, kind, meta_ad_id,"
    " ad_name) VALUES (:id, :t, :set, 'act_1', :kind, :ad, 'Synthetic ad')"
)
INSERT_CAMPAIGN: Final = (
    "INSERT INTO ad_campaigns (id, tenant_id, social_set_id, ad_account_id, meta_campaign_id,"
    " name, configured_status, effective_status, currency, budget_type, budget_level,"
    " lifetime_spend, pacing_state, pacing_evaluated_at, first_seen_at, last_seen_at)"
    " VALUES (:id, :t, :set, 'act_1', 'camp-1', 'Synthetic campaign', 'ACTIVE', 'ACTIVE', 'USD',"
    " 'DAILY', 'CAMPAIGN', 0, 'ON_TRACK', now(), now(), now())"
)
INSERT_OUTBOX: Final = (
    "INSERT INTO outbox_events (id, tenant_id, job_id, event_type, payload, attempts)"
    " VALUES (:id, :t, NULL, :event_type, '{}', 0)"
)


@dataclass(frozen=True, slots=True)
class Rows:
    set_a: UUID
    alert_a: UUID
    campaign_a: UUID


@asynccontextmanager
async def _refused(connection: AsyncConnection) -> AsyncIterator[None]:
    # A statement the database refuses aborts the transaction, so it runs in a savepoint.
    async with connection.begin_nested():
        yield


@pytest.fixture
async def rows(connection: AsyncConnection, world: World) -> Rows:
    set_a, alert_a, campaign_a = uuid4(), uuid4(), uuid4()
    tenant = world.a.tenant_id
    await owner_sql(connection, tenant, INSERT_SOCIAL_SET, {"id": set_a, "t": tenant, "key": "a"})
    await owner_sql(
        connection,
        tenant,
        INSERT_ALERT,
        {"id": alert_a, "t": tenant, "set": set_a, "kind": KIND, "ad": "ad-1"},
    )
    await owner_sql(
        connection, tenant, INSERT_CAMPAIGN, {"id": campaign_a, "t": tenant, "set": set_a}
    )
    await owner_sql(
        connection, tenant, INSERT_RECIPIENT, {"t": tenant, "email": "a@example.invalid"}
    )
    await owner_sql(
        connection,
        world.b.tenant_id,
        INSERT_RECIPIENT,
        {"t": world.b.tenant_id, "email": "b@example.invalid"},
    )
    return Rows(set_a=set_a, alert_a=alert_a, campaign_a=campaign_a)


async def _owner_insert_refused(connection: AsyncConnection, tenant: UUID, email: str) -> None:
    # The savepoint sits inside the owner context, so the role is restored after the rollback.
    async with as_tenant_owner(connection, tenant), _refused(connection):
        await connection.execute(text(INSERT_RECIPIENT), {"t": tenant, "email": email})


async def _emails(connection: AsyncConnection) -> list[str]:
    result = await connection.execute(text("SELECT email FROM alert_recipients ORDER BY email"))
    return list(result.scalars())


async def test_the_worker_reads_only_its_own_tenants_recipients(
    connection: AsyncConnection, world: World, rows: Rows
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    in_a = await _emails(connection)
    await bind_test_tenant(connection, world.b.tenant_id)
    in_b = await _emails(connection)
    # No tenant bound: nothing at all.
    await connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))
    unbound = await _emails(connection)

    assert (in_a, in_b, unbound) == (["a@example.invalid"], ["b@example.invalid"], [])


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO alert_recipients (tenant_id, email, created_by)"
        " VALUES (:t, 'new@example.invalid', 'worker')",
        "UPDATE alert_recipients SET created_by = 'worker'",
        "DELETE FROM alert_recipients",
    ],
)
async def test_the_worker_cannot_write_recipients(
    connection: AsyncConnection, world: World, rows: Rows, statement: str
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied for table alert_recipients"):
        async with _refused(connection):
            await connection.execute(text(statement), {"t": world.a.tenant_id})


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT count(*) FROM alert_recipients",
        "INSERT INTO alert_recipients (tenant_id, email, created_by)"
        " VALUES (:t, 'new@example.invalid', 'api')",
        "UPDATE alert_recipients SET created_by = 'api'",
        "DELETE FROM alert_recipients",
    ],
)
async def test_the_api_role_has_no_access_to_recipients(
    connection: AsyncConnection, world: World, rows: Rows, statement: str
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied for table alert_recipients"):
        async with _refused(connection):
            await connection.execute(text(statement), {"t": world.a.tenant_id})


async def test_the_recipient_grants_are_exactly_the_agreed_ones(
    connection: AsyncConnection,
) -> None:
    result = await connection.execute(
        text(
            "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'alert_recipients'"
            " AND grantee IN ('marketing_app', 'marketing_worker')"
        )
    )

    assert {(row.grantee, row.privilege_type) for row in result} == {(WORKER_ROLE, "SELECT")}


async def test_an_upper_case_address_is_refused(
    connection: AsyncConnection, world: World, rows: Rows
) -> None:
    with pytest.raises(IntegrityError, match="ck_alert_recipients_email_lowercase"):
        await _owner_insert_refused(connection, world.a.tenant_id, "New@Example.invalid")


async def test_an_address_is_stored_once_per_tenant(
    connection: AsyncConnection, world: World, rows: Rows
) -> None:
    with pytest.raises(IntegrityError, match="pk_alert_recipients"):
        await _owner_insert_refused(connection, world.a.tenant_id, "a@example.invalid")
    # The same address under another tenant is another row.
    await owner_sql(
        connection,
        world.b.tenant_id,
        INSERT_RECIPIENT,
        {"t": world.b.tenant_id, "email": "a@example.invalid"},
    )


async def test_a_recipient_needs_an_existing_tenant(connection: AsyncConnection) -> None:
    with pytest.raises(IntegrityError, match="fk_alert_recipients_tenant_id_tenants"):
        await _owner_insert_refused(connection, uuid4(), "a@example.invalid")


async def test_the_worker_can_queue_an_alert_email_event_without_a_job(
    connection: AsyncConnection, world: World
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    await connection.execute(
        text(INSERT_OUTBOX),
        {"id": uuid4(), "t": world.a.tenant_id, "event_type": ALERT_EMAIL_EVENT},
    )

    count = await connection.scalar(
        text("SELECT count(*) FROM outbox_events WHERE event_type = :t AND job_id IS NULL"),
        {"t": ALERT_EMAIL_EVENT},
    )
    assert count == 1


@pytest.mark.parametrize(
    "event_type",
    ["job.run", "alert_email", "alert_emailX.send", "x.alert_email.send", "alert_email_send"],
)
async def test_other_events_still_need_a_job(
    connection: AsyncConnection, world: World, event_type: str
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(IntegrityError, match=OUTBOX_CHECK):
        async with _refused(connection):
            await connection.execute(
                text(INSERT_OUTBOX),
                {"id": uuid4(), "t": world.a.tenant_id, "event_type": event_type},
            )


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "alert_emails_migration", ROOT / "migrations" / "versions" / MIGRATION_FILE
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_outbox_check_is_validated_and_matches_the_model(
    connection: AsyncConnection,
) -> None:
    constraint = (
        await connection.execute(
            text(
                "SELECT convalidated, pg_get_constraintdef(oid) AS definition FROM pg_constraint"
                " WHERE conrelid = 'outbox_events'::regclass AND conname = :name"
            ),
            {"name": OUTBOX_CHECK},
        )
    ).one()

    assert constraint.convalidated
    assert "alert_email" in constraint.definition
    # The migration and the model write the same CHECK text.
    assert _migration().NEW_JOB_ID_CHECK == JOB_ID_UNLESS_DOMAIN_EVENT


async def test_a_new_alert_is_not_queued_and_the_column_has_no_default(
    connection: AsyncConnection, world: World, rows: Rows
) -> None:
    result = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT email_queued_at FROM policy_alerts WHERE id = :id",
        {"id": rows.alert_a},
    )
    default = await connection.scalar(
        text(
            "SELECT column_default FROM information_schema.columns"
            " WHERE table_name = 'policy_alerts' AND column_name = 'email_queued_at'"
        )
    )
    campaign = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT pacing_email_queued_at, pacing_email_owed FROM ad_campaigns WHERE id = :id",
        {"id": rows.campaign_a},
    )
    campaign_default = await connection.scalar(
        text(
            "SELECT column_default FROM information_schema.columns"
            " WHERE table_name = 'ad_campaigns' AND column_name = 'pacing_email_queued_at'"
        )
    )

    assert (result[0].email_queued_at, default) == (None, None)
    assert (campaign[0].pacing_email_queued_at, campaign_default) == (None, None)
    # A campaign row the sync did not write an alert state for owes no email.
    assert campaign[0].pacing_email_owed is False


@pytest.mark.parametrize(
    ("table", "column", "key"),
    [
        ("policy_alerts", "email_queued_at", "alert_a"),
        ("ad_campaigns", "pacing_email_queued_at", "campaign_a"),
    ],
)
async def test_the_worker_can_set_a_queued_at_column_and_the_api_cannot(
    connection: AsyncConnection, world: World, rows: Rows, table: str, column: str, key: str
) -> None:
    row_id = getattr(rows, key)
    # Fixed statement from the list above, never input.
    statement = text(f"UPDATE {table} SET {column} = now() WHERE id = :id")  # noqa: S608
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    updated = await connection.execute(statement, {"id": row_id})

    await as_role(connection, APP_ROLE)
    with pytest.raises(DBAPIError, match=f"permission denied for table {table}"):
        async with _refused(connection):
            await connection.execute(statement, {"id": row_id})

    assert updated.rowcount == 1
    # The API may still read the column: its table-wide SELECT covers it.
    privileges = (
        await connection.execute(
            text(
                "SELECT has_column_privilege(:role, :table, :column, 'SELECT') AS can_read,"
                " has_column_privilege(:role, :table, :column, 'UPDATE') AS can_write"
            ),
            {"role": APP_ROLE, "table": table, "column": column},
        )
    ).one()
    assert (privileges.can_read, privileges.can_write) == (True, False)


# The migration on a database that already holds rows: a scratch database of its own, so a failure
# here can't leave the shared test database half-migrated. Copied from tests/test_migrations.py,
# which a test module may not import.


def _migrate(owner_url: URL, revision: str, *, down: bool = False) -> None:
    # Never let this point anywhere but the scratch database: a downgrade here drops tables.
    assert str(owner_url.database).endswith(SCRATCH_SUFFIX)
    step = command.downgrade if down else command.upgrade
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MIGRATION_DATABASE_URL", owner_url.render_as_string(hide_password=False))
        step(Config(str(ROOT / "alembic.ini")), revision)


@pytest.fixture
async def scratch_database(test_env: IntegrationEnv) -> AsyncIterator[URL]:
    owner_url = make_url(test_env.test_migration_database_url.get_secret_value())
    name = f"{owner_url.database}{SCRATCH_SUFFIX}"
    # Database names can't be bound parameters; this one comes from test config, checked here.
    assert re.fullmatch(r"[a-z0-9_]+", name, flags=re.ASCII)
    drop = text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin = create_async_engine(owner_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(drop)
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
        yield owner_url.set(database=name)
    finally:
        async with admin.connect() as conn:
            await conn.execute(drop)
        await admin.dispose()


async def _bind(conn: AsyncConnection, tenant: UUID) -> None:
    await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})


async def test_the_migration_fills_existing_alerts_and_refuses_to_drop_addresses(
    scratch_database: URL,
) -> None:
    tenant, social_set = uuid4(), uuid4()
    open_alert, resolved_alert = uuid4(), uuid4()
    await asyncio.to_thread(_migrate, scratch_database, PREVIOUS_REVISION)
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            await conn.execute(
                text("INSERT INTO tenants (id, name) VALUES (:t, 'Scratch tenant')"), {"t": tenant}
            )
            await conn.execute(
                text(INSERT_SOCIAL_SET), {"id": social_set, "t": tenant, "key": "scratch"}
            )
            for alert, ad in ((open_alert, "ad-1"), (resolved_alert, "ad-2")):
                await conn.execute(
                    text(INSERT_ALERT),
                    {"id": alert, "t": tenant, "set": social_set, "kind": KIND, "ad": ad},
                )
            await conn.execute(
                text("UPDATE policy_alerts SET resolved_at = now() WHERE id = :id"),
                {"id": resolved_alert},
            )

        await asyncio.to_thread(_migrate, scratch_database, REVISION)
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            # Filled at the migration, so after the alerts were opened and before now.
            filled = (
                await conn.execute(
                    text(
                        "SELECT count(*) FILTER (WHERE email_queued_at >= opened_at"
                        " AND email_queued_at <= now()) AS filled, count(*) AS total"
                        " FROM policy_alerts"
                    )
                )
            ).one()
            await conn.execute(
                text(INSERT_ALERT),
                {"id": uuid4(), "t": tenant, "set": social_set, "kind": KIND, "ad": "ad-3"},
            )
            new_alert = await conn.scalar(
                text("SELECT email_queued_at FROM policy_alerts WHERE meta_ad_id = 'ad-3'")
            )
            await conn.execute(text(INSERT_RECIPIENT), {"t": tenant, "email": "a@example.invalid"})
            await conn.execute(
                text(INSERT_OUTBOX), {"id": uuid4(), "t": tenant, "event_type": ALERT_EMAIL_EVENT}
            )
        assert (tuple(filled), new_alert) == ((2, 2), None)

        # A stored address stops the rollback before it changes anything.
        with pytest.raises(RuntimeError, match=f"Refusing to downgrade {REVISION}: 1 alert"):
            await asyncio.to_thread(_migrate, scratch_database, PREVIOUS_REVISION, down=True)
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            kept = (
                await conn.execute(
                    text(
                        "SELECT (SELECT count(*) FROM alert_recipients) AS recipients,"
                        " (SELECT count(*) FROM outbox_events) AS events,"
                        " (SELECT version_num FROM alembic_version) AS version,"
                        " (SELECT count(*) FROM information_schema.columns"
                        "  WHERE table_name = 'policy_alerts'"
                        "  AND column_name = 'email_queued_at') AS column_kept,"
                        " (SELECT relforcerowsecurity FROM pg_class"
                        "  WHERE relname = 'alert_recipients') AS forced"
                    )
                )
            ).one()
        assert tuple(kept) == (1, 1, REVISION, 1, True)

        # With the addresses gone the rollback runs: the table and the columns go, and so does
        # the queued event that the older CHECK would refuse.
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            await conn.execute(text("DELETE FROM alert_recipients"))
        await asyncio.to_thread(_migrate, scratch_database, PREVIOUS_REVISION, down=True)
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            rolled_back = (
                await conn.execute(
                    text(
                        "SELECT to_regclass('alert_recipients') IS NULL AS table_gone,"
                        " (SELECT count(*) FROM outbox_events) AS events,"
                        " (SELECT count(*) FROM information_schema.columns"
                        "  WHERE column_name IN ('email_queued_at', 'pacing_email_queued_at',"
                        "   'pacing_email_owed'))"
                        "  AS columns_left,"
                        " (SELECT convalidated FROM pg_constraint"
                        "  WHERE conname = :check) AS check_validated,"
                        " (SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                        "  WHERE conname = :check) AS definition,"
                        " (SELECT version_num FROM alembic_version) AS version"
                    ),
                    {"check": OUTBOX_CHECK},
                )
            ).one()
            # The rollback turned FORCE row level security off to delete the events: it is back.
            forced = await conn.scalar(
                text("SELECT relforcerowsecurity FROM pg_class WHERE relname = 'outbox_events'")
            )
        assert (
            rolled_back.table_gone,
            rolled_back.events,
            rolled_back.columns_left,
            rolled_back.version,
        ) == (True, 0, 0, PREVIOUS_REVISION)
        assert rolled_back.check_validated
        assert "alert_email" not in rolled_back.definition
        assert forced is True

        # Rolling forward again stamps the alerts that exist as already emailed.
        await asyncio.to_thread(_migrate, scratch_database, REVISION)
        async with owner.begin() as conn:
            await _bind(conn, tenant)
            refilled = await conn.scalar(
                text("SELECT count(*) FROM policy_alerts WHERE email_queued_at IS NOT NULL")
            )
        assert refilled == 3
    finally:
        await owner.dispose()
