# Usage reconciliation tables and functions (NRC-42, NRC-43): tenant isolation, grants per role,
# and the worker-only cross-tenant reads. Seeded rows are synthetic.

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import BillingAlert, TenantAllocation, UsageBalanceRecord, UsageReconciliationRun
from app.models.enums import (
    AllocationPeriod,
    BalanceRecordBasis,
    BillingAlertKind,
    ReconciliationStatus,
)
from app.models.jobs import SpendState
from tests.conftest import (
    APP_ROLE,
    WORKER_ROLE,
    World,
    as_role,
    as_tenant_owner,
    bind_test_tenant,
    seed_usage_creative,
    seed_usage_job,
)

NOW = datetime.now(tz=UTC).replace(microsecond=0)
PROVIDER = "higgsfield"


async def _run(conn: AsyncConnection) -> UUID:
    run_id = uuid4()
    await conn.execute(text("RESET ROLE"))
    await conn.execute(
        insert(UsageReconciliationRun).values(
            id=run_id,
            provider=PROVIDER,
            key_ref="0" * 16,
            status=ReconciliationStatus.SUCCEEDED,
            window_start=NOW - timedelta(hours=2),
            window_end=NOW - timedelta(hours=1),
            started_at=NOW,
        )
    )
    await conn.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
    return run_id


async def _tenant_rows(conn: AsyncConnection, tenant_id: UUID, run_id: UUID) -> None:
    async with as_tenant_owner(conn, tenant_id):
        await conn.execute(
            insert(UsageBalanceRecord).values(
                tenant_id=tenant_id,
                run_id=run_id,
                provider=PROVIDER,
                basis=BalanceRecordBasis.COMPUTED,
                computed_at=NOW,
                amount_usd_micros=1_000_000,
                billed_confirmed_usd_micros=0,
                billed_estimated_usd_micros=0,
                billed_at_reserve_usd_micros=0,
                reserved_usd_micros=0,
                snapshot_as_of=NOW,
                stale=False,
            )
        )
        await conn.execute(
            insert(BillingAlert).values(
                tenant_id=tenant_id,
                provider=PROVIDER,
                kind=BillingAlertKind.LOW_BALANCE,
                opened_at=NOW,
            )
        )
        await conn.execute(
            insert(TenantAllocation).values(
                tenant_id=tenant_id,
                provider=PROVIDER,
                period=AllocationPeriod.MONTH,
                amount_usd_micros=5_000_000,
                set_by="admin-a",
            )
        )


@pytest.mark.parametrize("table", ["usage_balance_records", "billing_alerts", "tenant_allocations"])
async def test_a_tenant_sees_only_its_own_usage_rows(
    connection: AsyncConnection, world: World, table: str
) -> None:
    run_id = await _run(connection)
    await _tenant_rows(connection, world.a.tenant_id, run_id)
    query = text(f"SELECT count(*) FROM {table}")  # noqa: S608  # fixed names

    for role in (APP_ROLE, WORKER_ROLE):
        await as_role(connection, role)
        await bind_test_tenant(connection, world.b.tenant_id)
        assert await connection.scalar(query) == 0
        await bind_test_tenant(connection, world.a.tenant_id)
        assert await connection.scalar(query) == 1


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO usage_balance_records (id) VALUES (gen_random_uuid())",
        "INSERT INTO billing_alerts (id) VALUES (gen_random_uuid())",
        "UPDATE billing_alerts SET cleared_at = now()",
        "UPDATE tenant_allocations SET amount_usd_micros = 0",
        "DELETE FROM tenant_allocations",
        "SELECT 1 FROM usage_reconciliation_runs",
        "SELECT 1 FROM provider_usage_buckets",
    ],
)
async def test_the_api_role_cannot_write_computed_rows_or_read_global_usage(
    connection: AsyncConnection, world: World, statement: str
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied"):
        async with connection.begin_nested():
            await connection.execute(text(statement))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO tenant_allocations (id) VALUES (gen_random_uuid())",
        "UPDATE usage_balance_records SET stale = true",
        "UPDATE billing_alerts SET kind = 'LOW_BALANCE'",
        "UPDATE provider_usage_buckets SET cost_usd_micros = 0",
        "DELETE FROM provider_usage_buckets",
        "DELETE FROM usage_reconciliation_runs",
        "INSERT INTO provider_balance_entries (id) VALUES (gen_random_uuid())",
    ],
)
async def test_the_worker_cannot_set_allocations_or_rewrite_usage_figures(
    connection: AsyncConnection, world: World, statement: str
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied"):
        async with connection.begin_nested():
            await connection.execute(text(statement))


async def _billed(conn: AsyncConnection, world: World) -> tuple[UUID, UUID]:
    a_creative = await seed_usage_creative(conn, world.a)
    b_creative = await seed_usage_creative(conn, world.b)
    common = {
        "provider": PROVIDER,
        "provider_spend_state": SpendState.COMMITTED,
        "provider_cost_estimate_usd_micros": 6_000,
    }
    a_job = await seed_usage_job(
        conn,
        world.a,
        a_creative,
        created_at=NOW - timedelta(hours=3),
        **common,
        completed_at=NOW - timedelta(minutes=150),
    )
    b_job = await seed_usage_job(
        conn,
        world.b,
        b_creative,
        created_at=NOW - timedelta(hours=3),
        **common,
        completed_at=NOW - timedelta(minutes=140),
    )
    # Not billed, another provider, outside the window: never listed.
    await seed_usage_job(
        conn,
        world.a,
        a_creative,
        created_at=NOW - timedelta(hours=3),
        provider=PROVIDER,
        provider_spend_state=SpendState.RELEASED,
        completed_at=NOW - timedelta(minutes=150),
    )
    await seed_usage_job(
        conn,
        world.a,
        a_creative,
        created_at=NOW - timedelta(hours=3),
        provider_spend_state=SpendState.COMMITTED,
        completed_at=NOW - timedelta(minutes=150),
    )
    await seed_usage_job(
        conn,
        world.a,
        a_creative,
        created_at=NOW - timedelta(hours=9),
        **common,
        completed_at=NOW - timedelta(hours=8),
    )
    return a_job, b_job


async def test_the_worker_lists_billed_jobs_of_every_tenant_in_a_window(
    connection: AsyncConnection, world: World
) -> None:
    a_job, b_job = await _billed(connection, world)
    await as_role(connection, WORKER_ROLE)
    await connection.execute(text("SELECT set_config('app.tenant_id', '', true)"))

    rows = (
        await connection.execute(
            text("SELECT * FROM usage_billed_jobs(:p, :start, :end, 1000)"),
            {"p": PROVIDER, "start": NOW - timedelta(hours=3), "end": NOW - timedelta(hours=2)},
        )
    ).all()

    assert [(row.tenant_id, row.job_id) for row in rows] == [
        (world.a.tenant_id, a_job),
        (world.b.tenant_id, b_job),
    ]
    assert {row.estimate_usd_micros for row in rows} == {6_000}


async def test_the_worker_lists_tenants_with_figures_or_priced_jobs(
    connection: AsyncConnection, world: World
) -> None:
    await _billed(connection, world)
    await as_role(connection, WORKER_ROLE)

    rows = await connection.execute(
        text("SELECT tenant_id FROM usage_tenants(:p, :since)"),
        {"p": PROVIDER, "since": NOW - timedelta(hours=4)},
    )

    assert {row.tenant_id for row in rows} == {world.a.tenant_id, world.b.tenant_id}


async def test_the_worker_lists_tenants_with_an_open_alert_however_idle(
    connection: AsyncConnection, world: World
) -> None:
    # No figure and no recent job: only A's open alert keeps it listed, so a later run can clear
    # it. B's alert is cleared already.
    for tenant, cleared_at in ((world.a, None), (world.b, NOW)):
        async with as_tenant_owner(connection, tenant.tenant_id):
            await connection.execute(
                insert(BillingAlert).values(
                    tenant_id=tenant.tenant_id,
                    provider=PROVIDER,
                    kind=BillingAlertKind.RECHARGE_NEEDED,
                    opened_at=NOW - timedelta(days=40),
                    cleared_at=cleared_at,
                )
            )
    await as_role(connection, WORKER_ROLE)

    rows = await connection.execute(
        text("SELECT tenant_id FROM usage_tenants(:p, :since)"),
        {"p": PROVIDER, "since": NOW},
    )

    assert {row.tenant_id for row in rows} == {world.a.tenant_id}


@pytest.mark.parametrize(
    "call",
    [
        "SELECT * FROM usage_billed_jobs('higgsfield', now(), now(), 1)",
        "SELECT * FROM usage_tenants('higgsfield', now())",
    ],
)
async def test_the_api_role_cannot_call_the_cross_tenant_usage_functions(
    connection: AsyncConnection, call: str
) -> None:
    await as_role(connection, APP_ROLE)

    with pytest.raises(DBAPIError, match="permission denied for function"):
        async with connection.begin_nested():
            await connection.execute(text(call))


async def test_one_open_alert_per_kind(connection: AsyncConnection, world: World) -> None:
    alert = {
        "tenant_id": world.a.tenant_id,
        "provider": PROVIDER,
        "kind": BillingAlertKind.STALE_SNAPSHOT,
        "opened_at": NOW,
    }
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(insert(BillingAlert).values(**alert, cleared_at=NOW))
        await connection.execute(insert(BillingAlert).values(**alert))
        with pytest.raises(DBAPIError, match="uq_billing_alerts_open"):
            async with connection.begin_nested():
                await connection.execute(insert(BillingAlert).values(**alert))
