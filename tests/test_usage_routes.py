# Usage routes added for NRC-42/43: billing alerts and the tenant allocation (the forecast is in
# test_usage_forecasts.py).
# Synthetic tenants, members and figures; tests run in simulator mode (provider "simulator").

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import BillingAlert, Membership, MembershipStudy
from app.models.enums import BillingAlertKind
from app.models.jobs import SpendState
from app.services import allocations
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from app.services.spend import usd_micros
from tests.conftest import (
    AuthHeaders,
    Sessions,
    World,
    _creative,
    _post_job,
    as_role,
    as_tenant_owner,
    seed_usage_creative,
    seed_usage_job,
)

ALERTS = "/v1/marketing/usage/alerts"
ALLOCATION = "/v1/marketing/usage/allocation"
BALANCE = "/v1/marketing/usage/balance"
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


async def _set(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, amount: object, **extra: object
) -> httpx.Response:
    return await client.put(
        ALLOCATION, headers=auth("admin-a", world.a.tenant_id), json={"amount": amount, **extra}
    )


async def test_an_allocation_is_set_read_and_removed_with_who_set_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    headers = auth("admin-a", world.a.tenant_id)

    none = (await client.get(ALLOCATION, headers=headers)).json()
    set_ = await _set(client, auth, world, "25.50")
    balance = (await client.get(BALANCE, headers=headers)).json()
    removed = await _set(client, auth, world, None)
    other = (await client.get(ALLOCATION, headers=auth("admin-b", world.b.tenant_id))).json()

    assert (none["amount"], none["remaining"], none["set_by"]) == (None, None, None)
    assert none["period"] == "MONTH"
    assert set_.status_code == 200
    assert (set_.json()["amount"], set_.json()["remaining"]) == ("25.500000", "25.500000")
    assert set_.json()["set_by"] == "admin-a"
    assert balance["allocation"] == {
        "allocated": "25.500000",
        "confirmed_used": "0.000000",
        "reserved": "0.000000",
        "remaining": "25.500000",
    }
    assert (removed.json()["amount"], removed.json()["set_by"]) == (None, "admin-a")
    assert other["amount"] is None


async def test_the_allocation_counts_only_this_months_generations(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    start = allocations.month_start(datetime.now(UTC))
    creative = await seed_usage_creative(connection, world.a)
    common = {"provider_spend_state": SpendState.COMMITTED}
    # Last second of last month, the first of this one, and one still held this month.
    await seed_usage_job(
        connection,
        world.a,
        creative,
        created_at=start - timedelta(seconds=1),
        provider_cost_estimate_usd_micros=9_000_000,
        **common,
    )
    await seed_usage_job(
        connection,
        world.a,
        creative,
        created_at=start,
        provider_cost_estimate_usd_micros=60_000,
        provider_cost_actual_usd_micros=55_000,
        **common,
    )
    await seed_usage_job(
        connection,
        world.a,
        creative,
        created_at=start + timedelta(seconds=1),
        provider_cost_estimate_usd_micros=28_000,
        provider_spend_state=SpendState.RESERVED,
    )
    await as_role(connection, "marketing_app")

    body = (await _set(client, auth, world, "1")).json()

    assert datetime.fromisoformat(body["period_start"]) == start
    assert (body["billed"], body["reserved"], body["remaining"]) == (
        "0.055000",
        "0.028000",
        "0.917000",
    )


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"amount": "-1"}, "amount"),
        ({"amount": "1.0000001"}, "amount"),
        ({"amount": "1000000.000001"}, "amount"),
        ({}, "amount"),
        ({"amount": "1", "period": "DAY"}, "period"),
    ],
)
async def test_an_allocation_outside_the_limits_is_refused(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    body: dict[str, object],
    field: str,
) -> None:
    await as_role(connection, "marketing_app")

    response = await client.put(ALLOCATION, headers=auth("admin-a", world.a.tenant_id), json=body)

    assert response.status_code == 422
    assert response.json()["details"]["fields"][0]["loc"][-1] == field


async def test_the_largest_allocation_is_accepted(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")

    response = await _set(client, auth, world, "1000000.000000")

    assert response.status_code == 200


@pytest.mark.parametrize(("allocated", "status"), [("0.089999", 429), ("0.090000", 202)])
async def test_a_new_generation_needs_the_models_highest_price_left_in_the_allocation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    members: None,
    allocated: str,
    status: int,
) -> None:
    # The simulator's model has no pinned price, so its highest price is the per-image cap
    # (GENERATION_MAX_COST_USD_PER_IMAGE, $0.09 by default).
    assert get_settings().generation_max_cost_usd_per_image == Decimal("0.09")
    creative_id = await _creative(client, auth, world.a, sessions)
    await as_role(connection, "marketing_app")
    assert (await _set(client, auth, world, allocated)).status_code == 200

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == status, response.text
    if status == 429:
        assert response.json()["code"] == "GENERATION_LIMIT_REACHED"
        assert response.json()["details"] == {"reason": "ALLOCATION_EXHAUSTED"}


@pytest.mark.parametrize(("allocated", "second"), [("0.180000", 202), ("0.179999", 429)])
async def test_generations_admitted_but_not_priced_yet_count_against_the_allocation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
    members: None,
    allocated: str,
    second: int,
) -> None:
    # Two requests in a row, the first still queued (no reservation yet): it is counted at its
    # model's highest price ($0.09), so the second needs $0.18 in all.
    first_draft = await _creative(client, auth, world.a, sessions)
    second_draft = await _creative(client, auth, world.a, sessions)
    await as_role(connection, "marketing_app")
    assert (await _set(client, auth, world, allocated)).status_code == 200

    first = await _post_job(client, auth, world, first_draft)
    response = await _post_job(client, auth, world, second_draft)

    assert first.status_code == 202, first.text
    assert response.status_code == second, response.text
    if second == 429:
        assert response.json()["details"] == {"reason": "ALLOCATION_EXHAUSTED"}


@pytest.mark.parametrize("model", sorted(PINNED_VIDEO_MODELS))
def test_a_clips_highest_price_for_the_allocation_is_the_per_clip_cap(model: str) -> None:
    # A clip is never counted at the per-image cap: its model is not in the image table. The
    # worker fails a clip priced above the cap (COST_ABOVE_LIMIT), so nothing costs more.
    settings = get_settings()
    assert settings.video_max_cost_usd_per_clip != settings.generation_max_cost_usd_per_image

    worst = allocations.worst_case_usd_micros(settings, model)

    assert worst == usd_micros(settings.video_max_cost_usd_per_clip)


async def test_only_an_administrator_sets_the_allocation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")

    anonymous = await client.put(ALLOCATION, json={"amount": "5"})
    publisher = await client.put(
        ALLOCATION, headers=auth("publisher-a", world.a.tenant_id), json={"amount": "5"}
    )

    assert (anonymous.status_code, publisher.status_code) == (401, 403)


@pytest.mark.parametrize(("method", "path"), [("GET", ALERTS), ("GET", ALLOCATION)])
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
