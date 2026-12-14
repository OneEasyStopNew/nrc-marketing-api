# Usage page (NRC-42, NRC-62): balance from recorded console figures, paid attempts and prices.
# Seeded jobs are synthetic and use the simulator provider (tests run in simulator mode).

import importlib.util
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import HttpUrl
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import (
    Asset,
    Membership,
    MembershipStudy,
    UsageBalanceRecord,
    UsageReconciliationRun,
)
from app.models.enums import (
    ActualCostSource,
    BalanceRecordBasis,
    EstimateBasis,
    ExecutionState,
    ReconciliationStatus,
)
from app.models.jobs import SpendState
from app.services import usage
from tests.conftest import (
    ROOT,
    AuthHeaders,
    SeededTenant,
    World,
    as_role,
    as_tenant_owner,
    seed_usage_creative,
    seed_usage_job,
)

BALANCE = "/v1/marketing/usage/balance"
ENTRIES = "/v1/marketing/usage/balance-entries"
ATTEMPTS = "/v1/marketing/usage/attempts"
PRICES = "/v1/marketing/usage/prices"
CONSOLE = "https://console.example.test/billing"
NOW = datetime.now(tz=UTC).replace(microsecond=0)
SNAPSHOT_AT = NOW - timedelta(hours=2)


@pytest.fixture
def usage_settings() -> Settings:
    return get_settings().model_copy(
        update={
            "usage_recharge_url": HttpUrl(CONSOLE),
            "usage_low_balance_usd": Decimal(5),
            "usage_safety_reserve_usd": Decimal(1),
            "usage_snapshot_max_age_hours": 3,
        }
    )


@pytest.fixture
def app_overrides(usage_settings: Settings) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_settings: lambda: usage_settings}


@pytest.fixture
async def members(connection: AsyncConnection, world: World) -> None:
    # admin-a and publisher-a in tenant A (both studies); admin-b in tenant B.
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
                insert(MembershipStudy),
                [
                    {"tenant_id": tenant.tenant_id, "user_sub": sub, "study_id": study}
                    for study in (tenant.study_id, tenant.closed_study_id)
                ],
            )


async def _seed_asset(
    conn: AsyncConnection, tenant: SeededTenant, job_id: UUID, creative_id: UUID
) -> None:
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(Asset).values(
                tenant_id=tenant.tenant_id,
                creative_id=creative_id,
                creative_version=1,
                job_id=job_id,
                origin="generated",
                bucket="fake",
                s3_key=f"synthetic/{uuid4()}.png",
                mime_type="image/png",
                width_px=1080,
                height_px=1080,
                size_bytes=1024,
                checksum_sha256="0" * 64,
                created_by="creator-a",
                created_at=NOW,
            )
        )


@pytest.fixture
async def seeded(connection: AsyncConnection, world: World, members: None) -> dict[str, UUID]:
    """Paid attempts in tenant A, in time order, one per status; one in tenant B."""
    cid = await seed_usage_creative(connection, world.a)
    t0 = NOW - timedelta(hours=3)
    # Billed before the console figure was taken: already inside it, never subtracted again.
    before = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=t0,
        completed_at=t0 + timedelta(seconds=30),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=60_000,
    )
    await _seed_asset(connection, world.a, before, cid)
    # Billed after it at the provider-reported cost; its image was replaced by a later one.
    reported = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(hours=1),
        completed_at=NOW - timedelta(minutes=59),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=60_000,
        provider_cost_actual_usd_micros=55_000,
        provider_request_id="req-reported",
    )
    await _seed_asset(connection, world.a, reported, cid)
    # Billed after it at the exact estimate (no cost in the provider's answer); the one in use.
    estimated = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(minutes=50),
        completed_at=NOW - timedelta(minutes=49),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=28_000,
        provider_request_id="req-estimated",
    )
    await _seed_asset(connection, world.a, estimated, cid)
    # Reached the provider and failed: nothing billed, the hold returned.
    refunded = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(minutes=40),
        state=ExecutionState.FAILED,
        completed_at=NOW - timedelta(minutes=39),
        provider_spend_state=SpendState.RELEASED,
        provider_cost_estimate_usd_micros=6_000,
        provider_request_id="req-failed",
    )
    # Released before it was ever sent.
    failed = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(minutes=30),
        state=ExecutionState.FAILED,
        provider_spend_state=SpendState.RELEASED,
        provider_cost_estimate_usd_micros=6_000,
    )
    running = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(minutes=20),
        state=ExecutionState.WAITING_PROVIDER,
        provider_spend_state=SpendState.RESERVED,
        provider_cost_estimate_usd_micros=60_000,
    )
    unknown = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW - timedelta(minutes=10),
        state=ExecutionState.UNKNOWN,
        provider_spend_state=SpendState.RESERVED,
        provider_cost_estimate_usd_micros=28_000,
    )
    # Never priced: not a paid attempt.
    await seed_usage_job(connection, world.a, cid, created_at=NOW - timedelta(minutes=5))
    cid_b = await seed_usage_creative(connection, world.b)
    await seed_usage_job(
        connection,
        world.b,
        cid_b,
        created_at=NOW - timedelta(minutes=45),
        completed_at=NOW - timedelta(minutes=44),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=999_000,
    )
    await as_role(connection, "marketing_app")
    return {
        "creative": cid,
        "before": before,
        "reported": reported,
        "estimated": estimated,
        "refunded": refunded,
        "failed": failed,
        "running": running,
        "unknown": unknown,
    }


async def _record(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, **body: Any
) -> httpx.Response:
    return await client.post(ENTRIES, headers=auth("admin-a", tenant.tenant_id), json=body)


# ---- Balance


async def test_balance_is_unavailable_until_a_console_figure_is_recorded(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    response = await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "UNAVAILABLE"
    assert (body["amount"], body["as_of"], body["basis"], body["snapshot"]) == (None,) * 4
    # Running and unknown generations are held even without a figure.
    assert body["reserved"] == "0.088000"
    assert body["low_threshold"] == "5.000000"
    assert body["recharge_url"] == CONSOLE
    assert response.headers["Cache-Control"] == "no-store"


async def test_balance_is_the_console_figure_plus_top_ups_less_what_was_billed_since(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    older = await _record(
        client,
        auth,
        world.a,
        kind="SNAPSHOT",
        amount="99",
        as_of=(NOW - timedelta(days=2)).isoformat(),
    )
    snapshot = await _record(
        client, auth, world.a, kind="SNAPSHOT", amount="50.00", as_of=SNAPSHOT_AT.isoformat()
    )
    top_up = await _record(
        client,
        auth,
        world.a,
        kind="TOP_UP",
        amount="10",
        as_of=(NOW - timedelta(minutes=30)).isoformat(),
        note="[SYNTHETIC] Added in the console",
    )
    assert (older.status_code, snapshot.status_code, top_up.status_code) == (201, 201, 201)
    assert snapshot.json()["recorded_by"] == "admin-a"
    assert snapshot.json()["amount"] == "50.000000"

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    # 50 + 10 - (0.055 reported + 0.028 estimate) billed after the figure; the earlier job is in it.
    assert body["source"] == "LIVE"
    assert body["basis"] == "LEDGER"
    assert body["amount"] == "59.917000"
    assert body["billed_since_snapshot"] == "0.083000"
    assert body["top_ups_since_snapshot"] == "10.000000"
    assert body["snapshot"] == {
        "amount": "50.000000",
        "as_of": SNAPSHOT_AT.isoformat().replace("+00:00", "Z"),
        "recorded_by": "admin-a",
    }
    assert body["reserved"] == "0.088000"
    # Tenant B's spending and figures never show for A, and A's never for B.
    other = (await client.get(BALANCE, headers=auth("admin-b", world.b.tenant_id))).json()
    assert other["source"] == "UNAVAILABLE"

    entries = (await client.get(ENTRIES, headers=auth("admin-a", world.a.tenant_id))).json()
    assert [e["kind"] for e in entries["items"]] == ["TOP_UP", "SNAPSHOT", "SNAPSHOT"]


async def test_balance_never_goes_below_zero(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    await _record(
        client, auth, world.a, kind="SNAPSHOT", amount="0.01", as_of=SNAPSHOT_AT.isoformat()
    )

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    assert body["amount"] == "0.000000"


async def test_recording_needs_an_admin_and_refuses_a_future_figure(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    publisher = await client.post(
        ENTRIES,
        headers=auth("publisher-a", world.a.tenant_id),
        json={"kind": "SNAPSHOT", "amount": "5"},
    )
    future = await _record(
        client,
        auth,
        world.a,
        kind="SNAPSHOT",
        amount="5",
        as_of=(NOW + timedelta(days=1)).isoformat(),
    )
    negative = await _record(client, auth, world.a, kind="TOP_UP", amount="-1")
    extra = await _record(client, auth, world.a, kind="TOP_UP", amount="1", card="4111")
    read = await client.get(BALANCE, headers=auth("publisher-a", world.a.tenant_id))

    assert publisher.status_code == 403
    assert future.status_code == 422
    assert future.json()["details"]["fields"][0]["loc"] == ["body", "as_of"]
    assert negative.status_code == 422
    assert extra.status_code == 422
    # Cost is management information: a publisher has analytics:read but not spend:read.
    assert read.status_code == 403


async def test_a_recorded_figure_cannot_be_rewritten_by_the_api_role(
    connection: AsyncConnection,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: dict[str, UUID],
) -> None:
    await _record(client, auth, world.a, kind="SNAPSHOT", amount="5", as_of=SNAPSHOT_AT.isoformat())
    await connection.execute(text("SAVEPOINT rewrite"))
    with pytest.raises(DBAPIError, match="permission denied"):
        await connection.execute(text("UPDATE provider_balance_entries SET amount_usd_micros = 1"))
    await connection.execute(text("ROLLBACK TO SAVEPOINT rewrite"))


# ---- Attempts


async def test_attempts_keep_estimate_bill_and_refund_apart(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    response = await client.get(ATTEMPTS, headers=auth("admin-a", world.a.tenant_id))

    assert response.status_code == 200, response.text
    body = response.json()
    by_id = {UUID(item["attempt_id"]): item for item in body["items"]}
    assert list(by_id) == [
        seeded[k]
        for k in ("unknown", "running", "failed", "refunded", "estimated", "reported", "before")
    ]
    status = {k: by_id[seeded[k]]["status"] for k in seeded if k != "creative"}
    assert status == {
        "before": "CONFIRMED",
        "reported": "CONFIRMED",
        "estimated": "CONFIRMED",
        "refunded": "REFUNDED",
        "failed": "FAILED",
        "running": "RESERVED",
        "unknown": "UNKNOWN",
    }
    reported, estimated = by_id[seeded["reported"]], by_id[seeded["estimated"]]
    assert (reported["estimated"], reported["confirmed"], reported["confirmed_from"]) == (
        "0.060000",
        "0.055000",
        "PROVIDER",
    )
    assert (estimated["confirmed"], estimated["confirmed_from"]) == ("0.028000", "ESTIMATE")
    assert by_id[seeded["refunded"]]["refunded"] == "0.006000"
    assert by_id[seeded["failed"]]["refunded"] is None
    assert by_id[seeded["running"]]["confirmed"] is None
    # Outcomes: the last image of the version is in use, the earlier ones were replaced.
    assert estimated["outcome"] == "USED"
    assert reported["outcome"] == "REPLACED"
    assert by_id[seeded["refunded"]]["outcome"] == "NO_OUTPUT"
    assert estimated["study_title"]
    assert estimated["requested_by"] == "creator-a"
    assert body["totals"] == {
        "attempts": 7,
        "estimated": "0.248000",
        "reserved": "0.088000",
        "confirmed": "0.143000",
        "refunded": "0.006000",
        "unknown": 2,
    }
    assert body["next_cursor"] is None


async def test_attempts_page_with_a_cursor_and_keep_range_totals(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    first = (await client.get(ATTEMPTS, headers=headers, params={"limit": 3})).json()
    second = (
        await client.get(
            ATTEMPTS, headers=headers, params={"limit": 3, "cursor": first["next_cursor"]}
        )
    ).json()
    third = (
        await client.get(
            ATTEMPTS, headers=headers, params={"limit": 3, "cursor": second["next_cursor"]}
        )
    ).json()

    seen = [i["attempt_id"] for page in (first, second, third) for i in page["items"]]
    assert len(seen) == len(set(seen)) == 7
    assert third["next_cursor"] is None
    assert first["totals"] == third["totals"]
    bad = await client.get(ATTEMPTS, headers=headers, params={"cursor": "not-a-cursor"})
    assert bad.status_code == 422


async def test_attempts_filter_by_post_and_day(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    tomorrow = (NOW + timedelta(days=1)).date().isoformat()
    none = (await client.get(ATTEMPTS, headers=headers, params={"from": tomorrow})).json()
    other = (
        await client.get(ATTEMPTS, headers=headers, params={"creative_id": str(uuid4())})
    ).json()
    backwards = await client.get(
        ATTEMPTS, headers=headers, params={"from": tomorrow, "to": NOW.date().isoformat()}
    )

    assert none["items"] == []
    assert none["totals"]["attempts"] == 0
    assert other["items"] == []
    assert backwards.status_code == 422


# ---- Prices


async def test_any_creator_reads_the_enabled_models_prices(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    response = await client.get(PRICES, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


def test_prices_list_each_enabled_pinned_model_once() -> None:
    settings = get_settings().model_copy(
        update={
            "higgsfield_model": "ideogram/v4.0",
            "higgsfield_models": ("ideogram/v4.0", "higgsfield-ai/soul/v2/standard"),
        }
    )

    listed = usage.prices(settings)

    assert [(p.model, p.unit_price, p.resolution, p.price_is_fixed) for p in listed.items] == [
        ("ideogram/v4.0", Decimal("0.060000"), "default", True),
        ("higgsfield-ai/soul/v2/standard", Decimal("0.006000"), "1080p", True),
    ]


# ---- Available to spend (NRC-43)


async def test_available_to_spend_keeps_back_the_hold_and_the_safety_reserve(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded: dict[str, UUID]
) -> None:
    await _record(
        client, auth, world.a, kind="SNAPSHOT", amount="50.00", as_of=SNAPSHOT_AT.isoformat()
    )

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    # 49.917 left, 0.088 held for running and unknown generations, 1 kept back.
    assert body["amount"] == "49.917000"
    assert body["safety_reserve"] == "1.000000"
    assert body["available_to_spend"] == "48.829000"
    # Two hours old, allowed three.
    assert (body["stale"], body["snapshot_age_seconds"] >= 7200) == (False, True)


@pytest.mark.parametrize(
    ("amount", "available"),
    # The console figure less 0.083 billed gives the amount; less 0.088 held and 1 kept back.
    [("1.171", "0.000000"), ("1.170", "0.000000"), ("1.172", "0.001000"), ("0.01", "0.000000")],
)
async def test_available_to_spend_is_never_below_zero(
    amount: str,
    available: str,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: dict[str, UUID],
) -> None:
    await _record(
        client, auth, world.a, kind="SNAPSHOT", amount=amount, as_of=SNAPSHOT_AT.isoformat()
    )

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    assert body["available_to_spend"] == available


@pytest.mark.parametrize(("hours_old", "stale"), [(2, False), (4, True)])
async def test_a_console_figure_older_than_the_limit_is_stale_but_still_used(
    hours_old: int,
    stale: bool,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
) -> None:
    as_of = NOW - timedelta(hours=hours_old)
    await _record(client, auth, world.a, kind="SNAPSHOT", amount="20", as_of=as_of.isoformat())

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    assert body["stale"] is stale
    assert body["amount"] == "20.000000"
    assert body["available_to_spend"] == "19.000000"


async def test_nothing_is_available_until_a_figure_is_recorded(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    assert body["available_to_spend"] is None
    assert (body["stale"], body["snapshot_age_seconds"]) == (None, None)
    assert body["safety_reserve"] == "1.000000"
    assert body["billed_confirmed_since_snapshot"] == "0.000000"


async def test_billed_since_the_figure_is_split_into_confirmed_estimated_and_reserve(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    seeded: dict[str, UUID],
) -> None:
    # Seeded after the figure: 0.055 reported, 0.028 estimated. Add a reserve-ceiling job (the
    # provider quoted no price), one old job with no basis, and a reserve job that reports a cost.
    def committed(minutes: int, **fields: Any) -> dict[str, Any]:
        return {
            "created_at": NOW - timedelta(minutes=minutes),
            "completed_at": NOW - timedelta(minutes=minutes - 1),
            "provider_spend_state": SpendState.COMMITTED,
            "provider_request_id": f"req-{minutes}",
            **fields,
        }

    creative = seeded["creative"]
    for fields in (
        committed(
            20,
            provider_cost_estimate_usd_micros=50_000,
            provider_estimate_basis=EstimateBasis.RESERVE_CEILING,
        ),
        committed(15, provider_cost_estimate_usd_micros=7_000),
        committed(
            12,
            provider_cost_estimate_usd_micros=50_000,
            provider_cost_actual_usd_micros=25_000,
            provider_estimate_basis=EstimateBasis.RESERVE_CEILING,
        ),
    ):
        await seed_usage_job(
            connection, world.a, creative, created_at=fields.pop("created_at"), **fields
        )
    await as_role(connection, "marketing_app")
    await _record(
        client, auth, world.a, kind="SNAPSHOT", amount="50.00", as_of=SNAPSHOT_AT.isoformat()
    )

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    # confirmed 0.055 + 0.025; estimated 0.028 + 0.007; at the reserve 0.050; total 0.165.
    assert body["billed_confirmed_since_snapshot"] == "0.080000"
    assert body["billed_estimated_since_snapshot"] == "0.035000"
    assert body["billed_at_reserve_since_snapshot"] == "0.050000"
    assert body["billed_since_snapshot"] == "0.165000"
    # Without a reported cost: the 0.028 and 0.007 estimates and the 0.050 reserve.
    assert body["unconfirmed_since_snapshot"] == 3
    assert body["reconciled_at"] is None


@pytest.mark.parametrize(
    ("age_seconds", "stale"), [(3 * 3600 - 1, False), (3 * 3600, False), (3 * 3600 + 1, True)]
)
def test_a_figure_is_stale_only_after_the_limit(age_seconds: int, stale: bool) -> None:
    assert usage.is_stale(age_seconds, 3) is stale


def test_a_figure_dated_ahead_of_the_clock_is_zero_seconds_old() -> None:
    assert usage.snapshot_age_seconds(NOW + timedelta(minutes=4), NOW) == 0
    assert usage.snapshot_age_seconds(NOW - timedelta(seconds=90), NOW) == 90


async def test_the_basis_backfill_labels_jobs_priced_before_the_column(
    connection: AsyncConnection, world: World, members: None
) -> None:
    # Rows as they stand at the previous head: an estimate and no basis.
    spec = importlib.util.spec_from_file_location(
        "usage_reconciliation",
        ROOT / "migrations" / "versions" / "20261210_b7e41c9a5d38_usage_reconciliation.py",
    )
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    cid = await seed_usage_creative(connection, world.a)
    studio = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW,
        model="marketing-studio/image",
        provider_cost_estimate_usd_micros=50_000,
    )
    quoted = await seed_usage_job(
        connection, world.a, cid, created_at=NOW, provider_cost_estimate_usd_micros=84_000
    )
    unpriced = await seed_usage_job(connection, world.a, cid, created_at=NOW)
    already = await seed_usage_job(
        connection,
        world.a,
        cid,
        created_at=NOW,
        model="marketing-studio/image",
        provider_cost_estimate_usd_micros=50_000,
        provider_estimate_basis=EstimateBasis.QUOTE,
    )

    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(text(migration.BACKFILL))
        rows = await connection.execute(
            text("SELECT id, provider_estimate_basis AS basis FROM jobs")
        )
        basis = {row.id: row.basis for row in rows}

    assert basis[studio] == "RESERVE_CEILING"
    assert basis[quoted] == "QUOTE"
    # Never guessed for a job that was not priced, and never overwritten.
    assert basis[unpriced] is None
    assert basis[already] == "QUOTE"


async def _computed(connection: AsyncConnection, tenant: SeededTenant, at: datetime) -> None:
    # A reconciliation run that computed this tenant's balance at `at` (synthetic figures).
    run_id = uuid4()
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        insert(UsageReconciliationRun).values(
            id=run_id,
            provider="simulator",
            key_ref="0" * 16,
            status=ReconciliationStatus.SUCCEEDED,
            window_start=at - timedelta(hours=3),
            window_end=at - timedelta(hours=2),
            started_at=at,
        )
    )
    async with as_tenant_owner(connection, tenant.tenant_id):
        await connection.execute(
            insert(UsageBalanceRecord).values(
                tenant_id=tenant.tenant_id,
                run_id=run_id,
                provider="simulator",
                basis=BalanceRecordBasis.COMPUTED,
                computed_at=at,
                amount_usd_micros=1,
                billed_confirmed_usd_micros=0,
                billed_estimated_usd_micros=0,
                billed_at_reserve_usd_micros=0,
                reserved_usd_micros=0,
                snapshot_as_of=at,
                stale=False,
            )
        )


async def test_the_balance_says_when_the_reconciliation_last_worked_it_out(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    members: None,
) -> None:
    await _computed(connection, world.a, NOW - timedelta(hours=2))
    await _computed(connection, world.a, NOW - timedelta(hours=1))
    # Another tenant's later run is not this tenant's reconciliation.
    await _computed(connection, world.b, NOW)
    await as_role(connection, "marketing_app")

    body = (await client.get(BALANCE, headers=auth("admin-a", world.a.tenant_id))).json()

    assert datetime.fromisoformat(body["reconciled_at"]) == NOW - timedelta(hours=1)


async def test_an_attempt_confirmed_by_the_usage_report_says_when(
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
        created_at=NOW - timedelta(hours=5),
        completed_at=NOW - timedelta(hours=5),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=6_000,
        provider_cost_actual_usd_micros=5_600,
        provider_cost_actual_source=ActualCostSource.USAGE_FLAT,
        provider_cost_confirmed_at=NOW - timedelta(hours=3),
    )
    await as_role(connection, "marketing_app")

    body = (await client.get(ATTEMPTS, headers=auth("admin-a", world.a.tenant_id))).json()

    attempt = body["items"][0]
    assert (attempt["confirmed"], attempt["confirmed_from"]) == ("0.005600", "PROVIDER")
    assert datetime.fromisoformat(attempt["reconciled_at"]) == NOW - timedelta(hours=3)
