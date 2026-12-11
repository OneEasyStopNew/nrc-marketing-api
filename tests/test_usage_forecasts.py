# POST /usage/forecasts (NRC-43): how many images a plan can afford, and whether it fits.
# Synthetic tenants, members and figures; tests run in simulator mode (provider "simulator") with
# the three pinned image models enabled.

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import Membership, MembershipStudy
from app.models.enums import ActualCostSource
from app.models.jobs import SpendState
from app.services import forecasts
from tests.conftest import (
    AuthHeaders,
    SeededTenant,
    World,
    as_role,
    as_tenant_owner,
    seed_usage_creative,
    seed_usage_job,
)

FORECASTS = "/v1/marketing/usage/forecasts"
ENTRIES = "/v1/marketing/usage/balance-entries"
ALLOCATION = "/v1/marketing/usage/allocation"
SOUL = "higgsfield-ai/soul/v2/standard"
STUDIO = "marketing-studio/image"
IDEOGRAM = "ideogram/v4.0"
NOW = datetime.now(tz=UTC).replace(microsecond=0)


@pytest.fixture
def usage_settings(request: pytest.FixtureRequest) -> Settings:
    # Indirect parametrize passes extra settings as a dict.
    update: dict[str, Any] = {"higgsfield_models": (SOUL, STUDIO, IDEOGRAM)}
    update.update(getattr(request, "param", {}))
    return get_settings().model_copy(update=update)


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


async def _snapshot(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    amount: str,
    as_of: datetime | None = None,
) -> None:
    body = {"kind": "SNAPSHOT", "amount": amount}
    if as_of is not None:
        body["as_of"] = as_of.isoformat()
    response = await client.post(ENTRIES, headers=auth("admin-a", world.a.tenant_id), json=body)
    assert response.status_code == 201, response.text


async def _forecast(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    *items: dict[str, object],
    sub: str = "admin-a",
    tenant: SeededTenant | None = None,
) -> httpx.Response:
    tenant_id = (tenant or world.a).tenant_id
    return await client.post(FORECASTS, headers=auth(sub, tenant_id), json={"items": list(items)})


async def _confirmed(
    conn: AsyncConnection,
    tenant: SeededTenant,
    model: str,
    micros: int,
    source: ActualCostSource,
    confirmed_days_ago: float,
) -> None:
    # A billed generation, created and billed before the test's console figure, whose cost the
    # usage report confirmed.
    creative = await seed_usage_creative(conn, tenant)
    await seed_usage_job(
        conn,
        tenant,
        creative,
        created_at=NOW - timedelta(days=30),
        model=model,
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=micros,
        provider_cost_actual_usd_micros=micros,
        provider_cost_actual_source=source,
        provider_cost_confirmed_at=NOW - timedelta(days=confirmed_days_ago),
    )


async def test_a_fixed_price_model_affords_the_floor_of_what_can_be_spent(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    response = await _forecast(client, auth, world, {"model": SOUL, "count": 10})
    other = await _forecast(
        client, auth, world, {"model": SOUL, "count": 10}, sub="admin-b", tenant=world.b
    )

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert (body["status"], body["reason"], body["fit"]) == ("AVAILABLE", None, "FITS")
    assert (body["available_to_spend"], body["allocation_remaining"], body["spendable"]) == (
        "1.000000",
        None,
        "1.000000",
    )
    assert (body["total_cost"], body["total_cost_max"]) == ("0.060000", "0.060000")
    assert body["regeneration_allowance"] == "0"
    item = body["items"][0]
    assert (item["kind"], item["status"], item["price_source"]) == ("image", "AVAILABLE", "PINNED")
    assert (item["unit_price"], item["unit_price_max"]) == ("0.006000", "0.006000")
    assert item["price_as_of"].startswith("2026-11-18T00:00:00")
    # 1.00 / 0.006 = 166.67: 166 images, never 167.
    assert (item["affordable_min"], item["affordable_max"]) == (166, 166)
    # Tenant B recorded no console figure: A's balance is never used for it.
    assert (other.json()["status"], other.json()["reason"]) == ("UNAVAILABLE", "NO_BALANCE")


@pytest.mark.parametrize(("balance", "fit"), [("0.120000", "FITS"), ("0.119999", "DOES_NOT_FIT")])
async def test_a_mixed_plan_fits_exactly_at_the_balance_and_not_one_micro_dollar_below(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    balance: str,
    fit: str,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, balance)

    body = (
        await _forecast(
            client, auth, world, {"model": SOUL, "count": 10}, {"model": IDEOGRAM, "count": 1}
        )
    ).json()

    assert (body["total_cost"], body["total_cost_max"], body["fit"]) == (
        "0.120000",
        "0.120000",
        fit,
    )


async def test_a_fixed_price_comes_from_the_latest_confirmed_usage_of_this_tenant_only(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    flat = ActualCostSource.USAGE_FLAT
    await _confirmed(connection, world.a, SOUL, 7_000, flat, confirmed_days_ago=2)
    await _confirmed(connection, world.a, SOUL, 5_000, flat, confirmed_days_ago=1)
    # Newer, but a zero cost is never a price (it would divide by zero).
    await _confirmed(connection, world.a, SOUL, 0, flat, confirmed_days_ago=0.5)
    # Another tenant's newer confirmed price is never read.
    await _confirmed(connection, world.b, SOUL, 1_000, flat, confirmed_days_ago=0.1)
    # Ideogram's only confirmed price is older than USAGE_PRICE_MAX_AGE_DAYS (14).
    await _confirmed(connection, world.a, IDEOGRAM, 50_000, flat, confirmed_days_ago=15)
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    body = (
        await _forecast(
            client, auth, world, {"model": SOUL, "count": 10}, {"model": IDEOGRAM, "count": 1}
        )
    ).json()

    soul, ideogram = body["items"]
    assert (soul["price_source"], soul["unit_price"], soul["unit_price_max"]) == (
        "USAGE",
        "0.005000",
        "0.005000",
    )
    assert datetime.fromisoformat(soul["price_as_of"]) == NOW - timedelta(days=1)
    assert (soul["cost"], soul["affordable_max"]) == ("0.050000", 200)
    assert (ideogram["price_source"], ideogram["unit_price"]) == ("PINNED", "0.060000")


async def test_a_token_priced_model_gets_a_range_from_its_confirmed_average_to_the_reserve(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    usage_settings: Settings,
) -> None:
    # A quote of a token-priced model can reach the per-image cap: its highest price.
    assert usage_settings.generation_max_cost_usd_per_image == Decimal("0.09")
    single = ActualCostSource.USAGE_SINGLE
    await _confirmed(connection, world.a, STUDIO, 20_000, single, confirmed_days_ago=3)
    await _confirmed(connection, world.a, STUDIO, 30_001, single, confirmed_days_ago=2)
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    body = (await _forecast(client, auth, world, {"model": STUDIO, "count": 30})).json()

    item = body["items"][0]
    # The average 25,000.5 micro-dollars, rounded up.
    assert (item["price_source"], item["unit_price"], item["unit_price_max"]) == (
        "USAGE",
        "0.025001",
        "0.090000",
    )
    assert datetime.fromisoformat(item["price_as_of"]) == NOW - timedelta(days=2)
    assert (item["affordable_min"], item["affordable_max"]) == (11, 39)
    assert (body["total_cost"], body["total_cost_max"], body["fit"]) == (
        "0.750030",
        "2.700000",
        "MAY_FIT",
    )


async def test_a_token_priced_model_without_confirmed_usage_starts_from_its_pinned_estimate(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    item = (await _forecast(client, auth, world, {"model": STUDIO, "count": 1})).json()["items"][0]

    assert (item["price_source"], item["unit_price"], item["unit_price_max"]) == (
        "PINNED",
        "0.028000",
        "0.090000",
    )


@pytest.mark.parametrize(
    "usage_settings", [{"usage_regeneration_allowance": Decimal("0.5")}], indirect=True
)
async def test_the_regeneration_allowance_counts_extra_attempts_per_image(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    body = (await _forecast(client, auth, world, {"model": SOUL, "count": 10})).json()

    assert body["regeneration_allowance"] == "0.5"
    # 10 images x 1.5 attempts x $0.006; $1.00 / $0.009 = 111.1 images.
    assert (body["total_cost"], body["items"][0]["affordable_max"]) == ("0.090000", 111)


async def test_the_allocation_caps_what_can_be_spent(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")
    allocated = await client.put(
        ALLOCATION, headers=auth("admin-a", world.a.tenant_id), json={"amount": "0.03"}
    )
    assert allocated.status_code == 200

    body = (await _forecast(client, auth, world, {"model": SOUL, "count": 10})).json()

    assert (body["available_to_spend"], body["allocation_remaining"], body["spendable"]) == (
        "1.000000",
        "0.030000",
        "0.030000",
    )
    assert (body["items"][0]["affordable_max"], body["fit"]) == (5, "DOES_NOT_FIT")


async def test_the_forecast_follows_spending_after_the_console_figure(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    creative = await seed_usage_creative(connection, world.a)
    await seed_usage_job(
        connection,
        world.a,
        creative,
        created_at=NOW,
        model=SOUL,
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=400_000,
    )
    await seed_usage_job(
        connection,
        world.a,
        creative,
        created_at=NOW,
        model=SOUL,
        provider_spend_state=SpendState.RESERVED,
        provider_cost_estimate_usd_micros=100_000,
    )
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00", as_of=NOW - timedelta(hours=1))

    body = (await _forecast(client, auth, world, {"model": SOUL, "count": 1})).json()

    # 1.00 less 0.40 billed since the figure and 0.10 held for a running generation.
    assert (body["available_to_spend"], body["items"][0]["affordable_max"]) == ("0.500000", 83)
    assert datetime.fromisoformat(body["balance_as_of"]) == NOW


async def test_a_stale_console_figure_gives_no_forecast_but_still_prices_the_plan(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    usage_settings: Settings,
) -> None:
    hours = usage_settings.usage_snapshot_max_age_hours
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00", as_of=NOW - timedelta(hours=hours, seconds=5))

    body = (await _forecast(client, auth, world, {"model": SOUL, "count": 10})).json()

    assert (body["status"], body["reason"], body["fit"]) == ("UNAVAILABLE", "STALE_BALANCE", None)
    assert (body["available_to_spend"], body["spendable"]) == (None, None)
    item = body["items"][0]
    assert (item["status"], item["unit_price"], item["cost"]) == (
        "AVAILABLE",
        "0.006000",
        "0.060000",
    )
    assert (item["affordable_min"], item["affordable_max"]) == (None, None)
    assert body["total_cost"] == "0.060000"


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ({"kind": "video", "model": "higgsfield-ai/dop/standard", "count": 2}, "VIDEO_NOT_PRICED"),
        ({"model": "flux-pro/kontext/max", "count": 2}, "MODEL_NOT_ENABLED"),
    ],
)
async def test_a_line_without_a_price_makes_the_plan_unavailable(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    line: dict[str, object],
    reason: str,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    body = (await _forecast(client, auth, world, {"model": SOUL, "count": 1}, line)).json()

    assert (body["status"], body["reason"], body["fit"]) == ("UNAVAILABLE", reason, None)
    assert (body["total_cost"], body["total_cost_max"]) == (None, None)
    priced, unpriced = body["items"]
    assert (priced["status"], priced["affordable_max"]) == ("AVAILABLE", 166)
    assert (unpriced["status"], unpriced["reason"], unpriced["unit_price"]) == (
        "UNAVAILABLE",
        reason,
        None,
    )


@pytest.mark.parametrize(("lines", "status"), [(20, 200), (21, 422)])
async def test_a_plan_has_at_most_the_configured_number_of_lines(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    usage_settings: Settings,
    lines: int,
    status: int,
) -> None:
    assert usage_settings.usage_forecast_max_items == 20
    await as_role(connection, "marketing_app")

    response = await _forecast(client, auth, world, *[{"model": SOUL, "count": 1}] * lines)

    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["details"]["fields"][0]["loc"] == ["body", "items"]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"items": []}, "items"),
        ({"items": [{"model": SOUL, "count": 0}]}, "count"),
        ({"items": [{"model": SOUL, "count": 100_001}]}, "count"),
        ({"items": [{"model": SOUL + "\n", "count": 1}]}, "model"),
        ({"items": [{"model": "m" * 101, "count": 1}]}, "model"),
        ({"items": [{"kind": "audio", "model": SOUL, "count": 1}]}, "kind"),
        ({"items": [{"model": SOUL, "count": 1, "price": "0"}]}, "price"),
    ],
)
async def test_a_malformed_plan_is_refused(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
    body: dict[str, object],
    field: str,
) -> None:
    await as_role(connection, "marketing_app")

    response = await client.post(FORECASTS, headers=auth("admin-a", world.a.tenant_id), json=body)

    assert response.status_code == 422
    assert response.json()["details"]["fields"][0]["loc"][-1] == field


async def test_the_largest_line_is_accepted(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")

    body = (await _forecast(client, auth, world, {"model": "m" * 100, "count": 100_000})).json()
    soul = (await _forecast(client, auth, world, {"model": SOUL, "count": 100_000})).json()

    assert body["items"][0]["reason"] == "MODEL_NOT_ENABLED"
    assert (soul["total_cost"], soul["fit"]) == ("600.000000", "DOES_NOT_FIT")


async def test_forecasts_need_a_token_and_spend_read(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    body = {"items": [{"model": SOUL, "count": 1}]}

    anonymous = await client.post(FORECASTS, json=body)
    publisher = await client.post(
        FORECASTS, headers=auth("publisher-a", world.a.tenant_id), json=body
    )

    assert anonymous.status_code == 401
    # A publisher has analytics:read but not spend:read: the balance is management information.
    assert publisher.status_code == 403


@contextmanager
def _queries(connection: AsyncConnection) -> Iterator[list[str]]:
    # Every data statement sent on the test's connection (not savepoints or session settings).
    seen: list[str] = []
    target = connection.sync_connection
    assert target is not None

    def count(*args: Any) -> None:
        statement = str(args[2])
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "WITH")) and (
            "set_config" not in statement
        ):
            seen.append(statement)

    event.listen(target, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        event.remove(target, "before_cursor_execute", count)


async def test_a_plan_is_priced_with_the_same_queries_whatever_its_size(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await as_role(connection, "marketing_app")
    await _snapshot(client, auth, world, "1.00")
    models = [SOUL, STUDIO, IDEOGRAM, "flux-pro/kontext/max"]
    plan = [{"model": models[i % len(models)], "count": i + 1} for i in range(20)]

    with _queries(connection) as one:
        assert (await _forecast(client, auth, world, plan[0])).status_code == 200
    with _queries(connection) as twenty:
        assert (await _forecast(client, auth, world, *plan)).status_code == 200

    assert one
    assert len(twenty) == len(one)


def test_no_price_never_divides() -> None:
    assert forecasts.affordable(1_000_000, 0, Decimal(1)) is None
    assert forecasts.affordable(None, 6_000, Decimal(1)) is None
    assert forecasts.affordable(0, 6_000, Decimal(1)) == 0


def test_the_expected_price_never_exceeds_the_highest() -> None:
    # A confirmed average above the cap (the cap was lowered since) is capped at it.
    settings = get_settings()
    confirmed = forecasts._Confirmed(120_000, NOW)
    price = forecasts.unit_price(STUDIO, settings, {}, {STUDIO: confirmed})
    assert (price.expected, price.highest) == (90_000, 90_000)
