# Usage routes added for NRC-42/43: billing alerts, the tenant allocation and the forecast.
# Synthetic tenants, members and figures; tests run in simulator mode (provider "simulator").

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import BillingAlert, Membership, MembershipStudy
from app.models.enums import BillingAlertKind
from tests.conftest import AuthHeaders, World, as_role, as_tenant_owner

ALERTS = "/v1/marketing/usage/alerts"
NOW = datetime.now(tz=UTC).replace(microsecond=0)


@pytest.fixture
def usage_settings() -> Settings:
    return get_settings()


@pytest.fixture
def app_overrides(usage_settings: Settings) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_settings: lambda: usage_settings}


@pytest.fixture
async def members(connection: AsyncConnection, world: World) -> None:
    # admin-a and publisher-a in tenant A; admin-b in tenant B.
    for tenant, sub, role in (
        (world.a, "admin-a", "admin"),
        (world.a, "publisher-a", "publisher"),
        (world.b, "admin-b", "admin"),
    ):
        async with as_tenant_owner(connection, tenant.tenant_id):
            await connection.execute(
                insert(Membership).values(tenant_id=tenant.tenant_id, user_sub=sub, roles=[role])
            )
            await connection.execute(
                insert(MembershipStudy).values(
                    tenant_id=tenant.tenant_id, user_sub=sub, study_id=tenant.study_id
                )
            )


async def _alert(
    conn: AsyncConnection,
    world: World,
    kind: BillingAlertKind,
    opened_hours_ago: int,
    cleared_hours_ago: int | None = None,
    *,
    tenant_b: bool = False,
) -> None:
    tenant = world.b if tenant_b else world.a
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(BillingAlert).values(
                tenant_id=tenant.tenant_id,
                provider="simulator",
                kind=kind,
                opened_at=NOW - timedelta(hours=opened_hours_ago),
                cleared_at=(
                    None if cleared_hours_ago is None else NOW - timedelta(hours=cleared_hours_ago)
                ),
                amount_usd_micros=3_500_000 if kind is BillingAlertKind.LOW_BALANCE else None,
            )
        )


async def test_alerts_list_open_first_then_recently_cleared_for_this_tenant_only(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await _alert(connection, world, BillingAlertKind.STALE_SNAPSHOT, 30, cleared_hours_ago=20)
    await _alert(connection, world, BillingAlertKind.RECHARGE_NEEDED, 10, cleared_hours_ago=2)
    await _alert(connection, world, BillingAlertKind.LOW_BALANCE, 5)
    await _alert(connection, world, BillingAlertKind.UNCONFIRMED_USAGE, 1, tenant_b=True)
    await as_role(connection, "marketing_app")

    response = await client.get(ALERTS, headers=auth("admin-a", world.a.tenant_id))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    items = response.json()["items"]
    assert [item["kind"] for item in items] == [
        "LOW_BALANCE",
        "RECHARGE_NEEDED",
        "STALE_SNAPSHOT",
    ]
    assert (items[0]["cleared_at"], items[0]["amount"]) == (None, "3.500000")
    assert items[1]["amount"] is None


async def test_another_tenant_sees_none_of_these_alerts(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await _alert(connection, world, BillingAlertKind.LOW_BALANCE, 5)
    await as_role(connection, "marketing_app")

    response = await client.get(ALERTS, headers=auth("admin-b", world.b.tenant_id))

    assert response.json() == {"items": []}


@pytest.mark.parametrize(("method", "path"), [("GET", ALERTS)])
async def test_usage_routes_need_a_token_and_spend_read(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    method: str,
    path: str,
) -> None:
    await as_role(connection, "marketing_app")

    anonymous = await client.request(method, path)
    publisher = await client.request(method, path, headers=auth("publisher-a", world.a.tenant_id))

    assert anonymous.status_code == 401
    # A publisher has analytics:read but not spend:read: cost is management information.
    assert publisher.status_code == 403
