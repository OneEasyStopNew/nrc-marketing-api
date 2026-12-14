# Hourly usage reconciliation (NRC-42, NRC-43): matching rules (pure), then whole runs on the
# worker's sessions with a fake usage report. Jobs, figures and keys are synthetic.

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import (
    BillingAlert,
    Job,
    ProviderBalanceEntry,
    ProviderSpend,
    ProviderUsageBucket,
    UsageBalanceRecord,
    UsageReconciliationRun,
)
from app.models.enums import (
    ActualCostSource,
    BalanceRecordBasis,
    BillingAlertKind,
    EstimateBasis,
    ReconciliationStatus,
)
from app.models.jobs import SpendState
from app.models.usage import BalanceEntryKind
from app.services import billing_alerts, usage_reconciliation
from app.services.providers.base import ProviderUnavailableError
from app.services.providers.higgsfield_usage import UsageReport, UsageRow
from app.services.usage_reconciliation import BilledJob, Confirmation, match, reconcile
from tests.conftest import (
    APP_ROLE,
    SeededTenant,
    Sessions,
    World,
    as_role,
    as_tenant_owner,
    bind_test_tenant,
    seed_usage_creative,
    seed_usage_job,
)

SOUL = "higgsfield-ai/soul/v2/standard"
STUDIO = "marketing-studio/image"
PROVIDER = "higgsfield"
KEY_REF = "f" * 16
# A run at 12:20 reads whole hours ending at 10:00 (90 minutes of lag), from 48 hours before.
NOW = datetime(2026, 12, 10, 12, 20, tzinfo=UTC)
H1 = datetime(2026, 12, 10, 7, tzinfo=UTC)
H2 = H1 + timedelta(hours=1)
HOURS = [H1, H2, H2 + timedelta(hours=1)]
TENANT_A, TENANT_B = uuid4(), uuid4()


def _row(model: str, hour: datetime, quantity: int, unit: int, cost: int | None = None) -> UsageRow:
    return UsageRow(
        hour=hour,
        model=model,
        quantity=quantity,
        unit_price_usd_micros=unit,
        cost_usd_micros=unit * quantity if cost is None else cost,
    )


def _job(model: str, at: datetime, tenant: UUID = TENANT_A, actual: int | None = None) -> BilledJob:
    return BilledJob(
        tenant_id=tenant,
        job_id=uuid4(),
        model=model,
        billed_at=at,
        estimate_usd_micros=6_000,
        actual_usd_micros=actual,
    )


# ---- Matching (pure)


def test_a_matched_flat_price_hour_confirms_every_job_at_the_unit_price() -> None:
    jobs = [_job(SOUL, H1 + timedelta(minutes=5)), _job(SOUL, H1 + timedelta(minutes=50))]

    result = match([_row(SOUL, H1, 2, 5_600)], jobs, HOURS, dedicated_key=True)

    assert result.confirmations == [
        Confirmation(TENANT_A, job.job_id, 5_600, ActualCostSource.USAGE_FLAT) for job in jobs
    ]
    assert (result.hours_matched, result.hours_mismatched) == (1, 0)


def test_a_token_priced_hour_with_one_image_confirms_its_whole_cost() -> None:
    job = _job(STUDIO, H1 + timedelta(minutes=10))

    result = match([_row(STUDIO, H1, 1, 25_200)], [job], HOURS, dedicated_key=True)

    assert result.confirmations == [
        Confirmation(TENANT_A, job.job_id, 25_200, ActualCostSource.USAGE_SINGLE)
    ]


def test_a_token_priced_hour_with_several_images_stays_estimated() -> None:
    jobs = [_job(STUDIO, H1 + timedelta(minutes=m)) for m in (5, 30)]

    result = match([_row(STUDIO, H1, 2, 26_900, cost=53_800)], jobs, HOURS, dedicated_key=True)

    assert result.confirmations == []
    assert result.hours_matched == 1


def test_counts_that_differ_confirm_nothing_and_are_counted() -> None:
    jobs = [_job(SOUL, H1 + timedelta(minutes=5))]

    result = match([_row(SOUL, H1, 2, 5_600)], jobs, [H1], dedicated_key=True)

    assert result.confirmations == []
    assert (result.hours_matched, result.hours_mismatched) == (0, 1)


def test_a_generation_counted_in_the_next_hour_matches_the_pair() -> None:
    # Both of ours finished in H1; the provider counted one of them in H2.
    jobs = [_job(SOUL, H1 + timedelta(minutes=58)), _job(SOUL, H1 + timedelta(minutes=59))]

    result = match(
        [_row(SOUL, H1, 1, 5_600), _row(SOUL, H2, 1, 5_600)], jobs, HOURS, dedicated_key=True
    )

    assert {c.job_id for c in result.confirmations} == {job.job_id for job in jobs}
    assert (result.hours_matched, result.hours_mismatched) == (2, 0)


@pytest.mark.parametrize(
    ("now", "last_hour_read"),
    [
        # An hour is read once the lag (90 minutes) has passed since it ended, not a second sooner.
        (datetime(2026, 12, 10, 11, 30, tzinfo=UTC), datetime(2026, 12, 10, 9, tzinfo=UTC)),
        (datetime(2026, 12, 10, 11, 29, 59, tzinfo=UTC), datetime(2026, 12, 10, 8, tzinfo=UTC)),
    ],
)
def test_hours_younger_than_the_lag_are_not_read_yet(
    now: datetime, last_hour_read: datetime
) -> None:
    settings = get_settings()
    assert (settings.usage_reconcile_lag_minutes, settings.usage_reconcile_lookback_hours) == (
        90,
        48,
    )

    start, end = usage_reconciliation.window(now, settings)

    assert end == last_hour_read + timedelta(hours=1)
    assert start == end - timedelta(hours=48)


@pytest.mark.parametrize(
    ("rows", "jobs"),
    [
        # Provider usage we did not record (a laptop or demo on the same key).
        ([_row(SOUL, H1, 1, 5_600)], []),
        # Our billed job, absent from the report though the lag has passed: logged as a
        # mismatch, left unconfirmed and read again by every run while it is in the window.
        ([], [_job(SOUL, H1 + timedelta(minutes=5))]),
    ],
)
def test_usage_on_one_side_only_is_a_mismatch(rows: list[UsageRow], jobs: list[BilledJob]) -> None:
    result = match(rows, jobs, [H1], dedicated_key=True)

    assert (result.confirmations, result.hours_mismatched) == ([], 1)


def test_figures_that_do_not_add_up_are_never_confirmed_at_a_flat_price() -> None:
    jobs = [_job(SOUL, H1 + timedelta(minutes=m)) for m in (5, 6)]

    result = match([_row(SOUL, H1, 2, 5_600, cost=11_000)], jobs, HOURS, dedicated_key=True)

    assert result.confirmations == []
    assert result.hours_matched == 1


def test_two_rows_with_different_prices_are_not_a_flat_price() -> None:
    jobs = [_job(SOUL, H1 + timedelta(minutes=m)) for m in (5, 6)]

    result = match(
        [_row(SOUL, H1, 1, 5_600), _row(SOUL, H1, 1, 6_000)], jobs, HOURS, dedicated_key=True
    )

    assert result.confirmations == []


def test_jobs_already_confirmed_are_left_alone() -> None:
    done = _job(SOUL, H1 + timedelta(minutes=5), actual=5_600)
    open_ = _job(SOUL, H1 + timedelta(minutes=6))

    result = match([_row(SOUL, H1, 2, 5_600)], [done, open_], HOURS, dedicated_key=True)

    assert [c.job_id for c in result.confirmations] == [open_.job_id]


def test_a_dedicated_key_two_tenants_use_confirms_each_tenants_jobs_at_the_flat_price() -> None:
    a = _job(SOUL, H1 + timedelta(minutes=5), TENANT_A)
    b = _job(SOUL, H1 + timedelta(minutes=6), TENANT_B)

    result = match([_row(SOUL, H1, 2, 5_600)], [a, b], HOURS, dedicated_key=True)

    assert {(c.tenant_id, c.amount_usd_micros) for c in result.confirmations} == {
        (TENANT_A, 5_600),
        (TENANT_B, 5_600),
    }


def test_an_unpinned_model_is_confirmed_only_when_alone_in_its_hour() -> None:
    job = _job("someone/else", H1 + timedelta(minutes=5))

    assert match(
        [_row("someone/else", H1, 1, 9_000)], [job], HOURS, dedicated_key=True
    ).confirmations[0].source == (ActualCostSource.USAGE_SINGLE)


@pytest.mark.parametrize(
    ("model", "row"),
    [(STUDIO, _row(STUDIO, H1, 1, 25_200)), (SOUL, _row(SOUL, H1, 1, 5_600))],
)
def test_an_outside_request_on_a_shared_key_never_becomes_a_confirmed_cost(
    model: str, row: UsageRow
) -> None:
    # Our job is missing from the report (late, or never billed) and a request from outside the
    # app on the same key fills its hour: the counts match, yet the figure isn't ours.
    ours = _job(model, H1 + timedelta(minutes=10))

    result = match([row], [ours], HOURS, dedicated_key=False)

    assert result.confirmations == []
    assert (result.hours_matched, result.confirmations_withheld) == (1, 1)


def test_a_dedicated_key_with_usage_we_cannot_account_for_confirms_nothing() -> None:
    # The report shows a generation in the last hour that none of our jobs explains: the key
    # isn't ours alone, so no equal count in the window can be trusted either.
    ours = _job(STUDIO, H1 + timedelta(minutes=10))
    rows = [_row(STUDIO, H1, 1, 25_200), _row(SOUL, HOURS[-1], 1, 5_600)]

    result = match(rows, [ours], HOURS, dedicated_key=True)

    assert result.confirmations == []
    assert (result.hours_unexplained, result.confirmations_withheld) == (1, 1)


def test_a_dedicated_key_still_confirms_while_the_report_lags_behind_our_jobs() -> None:
    # One of ours not in the report yet is our own usage, not someone else's.
    ours = _job(STUDIO, H1 + timedelta(minutes=10))
    late = _job(SOUL, HOURS[-1] + timedelta(minutes=5))

    result = match([_row(STUDIO, H1, 1, 25_200)], [ours, late], HOURS, dedicated_key=True)

    assert result.confirmations == [
        Confirmation(TENANT_A, ours.job_id, 25_200, ActualCostSource.USAGE_SINGLE)
    ]
    assert (result.hours_mismatched, result.hours_unexplained) == (1, 0)


# ---- Whole runs


class FakeUsage:
    key_ref = KEY_REF

    def __init__(
        self, rows: Sequence[UsageRow] = (), *, error: Exception | None = None, skipped: int = 0
    ) -> None:
        self.rows, self.error, self.skipped = tuple(rows), error, skipped
        self.calls: list[tuple[datetime, datetime]] = []
        self.hang = False
        self.called = asyncio.Event()

    async def hourly_usage(self, start: datetime, end: datetime) -> UsageReport:
        self.calls.append((start, end))
        self.called.set()
        if self.hang:
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return UsageReport(
            key_ref=KEY_REF, rows=self.rows, skipped=self.skipped, buckets=len(self.rows)
        )


@pytest.fixture
def live() -> Settings:
    # A key only this environment's worker uses, as production has it; staging's shared key is
    # tested on its own.
    return get_settings().model_copy(
        update={
            "generation_mode": "live",
            "usage_low_balance_usd": Decimal(5),
            "usage_snapshot_max_age_hours": 24,
            "usage_reconcile_dedicated_key": True,
        }
    )


@pytest.fixture(autouse=True)
async def committed_spend(connection: AsyncConnection) -> None:
    # As production has it: every committed job's estimate is in the counter.
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        update(ProviderSpend)
        .where(ProviderSpend.provider == PROVIDER)
        .values(committed_usd_micros=1_000_000)
    )


async def _billed(conn: AsyncConnection, tenant: SeededTenant, at: datetime, **fields: Any) -> UUID:
    creative = await seed_usage_creative(conn, tenant)
    values: dict[str, Any] = {
        "provider": PROVIDER,
        "model": SOUL,
        "provider_spend_state": SpendState.COMMITTED,
        "provider_cost_estimate_usd_micros": 6_000,
        "provider_estimate_basis": EstimateBasis.QUOTE,
        "completed_at": at,
        **fields,
    }
    return await seed_usage_job(
        conn, tenant, creative, created_at=at - timedelta(minutes=2), **values
    )


async def _figure(
    conn: AsyncConnection,
    tenant: SeededTenant,
    amount: int,
    as_of: datetime,
    kind: BalanceEntryKind = BalanceEntryKind.SNAPSHOT,
) -> None:
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(ProviderBalanceEntry).values(
                tenant_id=tenant.tenant_id,
                provider=PROVIDER,
                kind=kind,
                amount_usd_micros=amount,
                as_of=as_of,
                recorded_by="admin-a",
            )
        )


async def _job_row(conn: AsyncConnection, tenant: SeededTenant, job_id: UUID) -> Any:
    async with as_tenant_owner(conn, tenant.tenant_id):
        return (await conn.execute(select(Job).where(Job.id == job_id))).one()


async def _owner_scalar(conn: AsyncConnection, statement: Any) -> Any:
    await conn.execute(text("RESET ROLE"))
    return await conn.scalar(statement)


async def _run_row(conn: AsyncConnection, run_id: UUID) -> Any:
    await conn.execute(text("RESET ROLE"))
    return (
        await conn.execute(
            select(UsageReconciliationRun).where(UsageReconciliationRun.id == run_id)
        )
    ).one()


async def _committed(conn: AsyncConnection) -> int:
    return int(
        await _owner_scalar(
            conn,
            select(ProviderSpend.committed_usd_micros).where(ProviderSpend.provider == PROVIDER),
        )
    )


async def test_a_run_confirms_a_flat_price_hour_once_and_moves_the_spend_counter(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    job = await _billed(connection, world.a, H1 + timedelta(minutes=20))
    report = FakeUsage([_row(SOUL, H1, 1, 5_600)])

    summary = await reconcile(sessions, report, live, NOW)

    row = await _job_row(connection, world.a, job)
    assert (row.provider_cost_actual_usd_micros, row.provider_cost_actual_source) == (
        5_600,
        ActualCostSource.USAGE_FLAT,
    )
    assert row.provider_cost_confirmed_at == NOW
    assert await _committed(connection) == 1_000_000 - 400
    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.jobs_confirmed, run.confirmed_usd_micros) == (
        ReconciliationStatus.SUCCEEDED,
        1,
        5_600,
    )
    assert (run.window_start, run.window_end) == (
        datetime(2026, 12, 8, 10, tzinfo=UTC),
        datetime(2026, 12, 10, 10, tzinfo=UTC),
    )
    assert report.calls == [(run.window_start, run.window_end)]

    # The same hour again: nothing confirmed twice, the counter stays, the figure is seen again.
    again = await reconcile(sessions, report, live, NOW + timedelta(hours=1))

    assert (await _run_row(connection, again.run_id)).jobs_confirmed == 0
    assert await _committed(connection) == 1_000_000 - 400
    buckets = (
        await connection.execute(select(ProviderUsageBucket).where(ProviderUsageBucket.hour == H1))
    ).all()
    assert len(buckets) == 1
    assert buckets[0].first_seen_at == NOW
    assert buckets[0].last_seen_at == NOW + timedelta(hours=1)


async def test_changed_figures_for_an_hour_are_kept_beside_the_first(
    connection: AsyncConnection, sessions: Sessions, live: Settings
) -> None:
    await reconcile(sessions, FakeUsage([_row(SOUL, H1, 1, 5_600)]), live, NOW)
    await reconcile(sessions, FakeUsage([_row(SOUL, H1, 2, 5_600)]), live, NOW)

    assert (
        await _owner_scalar(
            connection,
            select(func.count())
            .select_from(ProviderUsageBucket)
            .where(ProviderUsageBucket.hour == H1),
        )
        == 2
    )


async def test_two_identical_rows_in_one_report_are_stored_once_and_both_count(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    # Split by a dimension the report request doesn't expand: same model, hour and figures.
    jobs = [await _billed(connection, world.a, H1 + timedelta(minutes=m)) for m in (10, 20)]
    report = FakeUsage([_row(SOUL, H1, 1, 5_600), _row(SOUL, H1, 1, 5_600)])

    summary = await reconcile(sessions, report, live, NOW)

    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.jobs_confirmed) == (ReconciliationStatus.SUCCEEDED, 2)
    for job in jobs:
        assert (await _job_row(connection, world.a, job)).provider_cost_actual_usd_micros == 5_600
    assert (
        await _owner_scalar(connection, select(func.count()).select_from(ProviderUsageBucket)) == 1
    )


async def test_a_report_of_the_longest_window_is_stored_in_batches(
    connection: AsyncConnection, sessions: Sessions, live: Settings
) -> None:
    # 744 hours x 5 models = 3,720 rows: 40,920 parameters in one statement, over asyncpg's
    # 32,767. The run still stores every figure.
    longest = live.model_copy(update={"usage_reconcile_lookback_hours": 744})
    start, end = usage_reconciliation.window(NOW, longest)
    hours = [start + timedelta(hours=n) for n in range(int((end - start) / timedelta(hours=1)))]
    models = [SOUL, STUDIO, "ideogram/v4.0", "other/one", "other/two"]
    rows = [_row(model, hour, 1, 5_600) for hour in hours for model in models]
    assert len(rows) == 3_720 > usage_reconciliation.STORE_BATCH_ROWS

    summary = await reconcile(sessions, FakeUsage(rows), longest, NOW)

    assert (await _run_row(connection, summary.run_id)).status is ReconciliationStatus.SUCCEEDED
    assert (
        await _owner_scalar(connection, select(func.count()).select_from(ProviderUsageBucket))
        == 3_720
    )


async def test_a_mismatched_hour_confirms_nothing(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    job = await _billed(connection, world.a, H1 + timedelta(minutes=20))

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, H1, 3, 5_600)]), live, NOW)

    assert (await _job_row(connection, world.a, job)).provider_cost_actual_usd_micros is None
    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.hours_mismatched, run.jobs_confirmed) == (
        ReconciliationStatus.SUCCEEDED,
        1,
        0,
    )
    assert await _committed(connection) == 1_000_000


async def test_a_shared_key_confirms_nothing_and_raises_no_unconfirmed_alert(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    shared = live.model_copy(update={"usage_reconcile_dedicated_key": False})
    assert get_settings().usage_reconcile_dedicated_key is False
    job = await _billed(connection, world.a, NOW - timedelta(hours=7))
    hour = usage_reconciliation.floor_hour(NOW - timedelta(hours=7))
    # Opened while the key was treated as dedicated and the report had nothing yet.
    await reconcile(sessions, FakeUsage(), live, NOW)
    assert set(await _open_alerts(connection, world.a)) == {BillingAlertKind.UNCONFIRMED_USAGE}

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, hour, 1, 5_600)]), shared, NOW)

    row = await _job_row(connection, world.a, job)
    assert (row.provider_cost_actual_usd_micros, row.provider_cost_actual_source) == (None, None)
    assert await _committed(connection) == 1_000_000
    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.hours_matched, run.jobs_confirmed) == (
        ReconciliationStatus.SUCCEEDED,
        1,
        0,
    )
    # The figure is still kept as evidence.
    assert (
        await _owner_scalar(connection, select(func.count()).select_from(ProviderUsageBucket)) == 1
    )
    # Billed seven hours ago and never confirmable on this key: the alert clears, none reopens.
    assert await _open_alerts(connection, world.a) == {}


async def test_a_dedicated_key_two_tenants_use_confirms_both_and_each_sees_only_its_own(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    a = await _billed(connection, world.a, H1 + timedelta(minutes=20))
    b = await _billed(connection, world.b, H1 + timedelta(minutes=25))

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, H1, 2, 5_600)]), live, NOW)

    assert (await _run_row(connection, summary.run_id)).jobs_confirmed == 2
    assert (await _job_row(connection, world.a, a)).provider_cost_actual_usd_micros == 5_600
    assert (await _job_row(connection, world.b, b)).provider_cost_actual_usd_micros == 5_600
    # The API role under tenant A never sees B's job (the owner reads every job).
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    assert (await connection.execute(select(Job.id).where(Job.id == b))).first() is None


async def test_a_token_priced_hour_with_two_images_keeps_both_estimated(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    fields = {"model": STUDIO, "provider_estimate_basis": EstimateBasis.RESERVE_CEILING}
    jobs = [
        await _billed(connection, world.a, H1 + timedelta(minutes=m), **fields) for m in (5, 30)
    ]

    summary = await reconcile(
        sessions, FakeUsage([_row(STUDIO, H1, 2, 26_900, cost=53_800)]), live, NOW
    )

    run = await _run_row(connection, summary.run_id)
    assert (run.hours_matched, run.jobs_confirmed) == (1, 0)
    for job in jobs:
        assert (await _job_row(connection, world.a, job)).provider_cost_actual_usd_micros is None


@pytest.mark.parametrize(
    ("error", "code"),
    [(ProviderUnavailableError("Higgsfield server error (HTTP 503)"), "PROVIDER_UNAVAILABLE")],
)
async def test_a_provider_failure_records_the_run_and_changes_nothing(
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    live: Settings,
    error: Exception,
    code: str,
) -> None:
    job = await _billed(connection, world.a, H1 + timedelta(minutes=20))

    summary = await reconcile(sessions, FakeUsage(error=error), live, NOW)

    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.error_code) == (ReconciliationStatus.FAILED, code)
    assert run.finished_at is not None
    assert (await _job_row(connection, world.a, job)).provider_cost_actual_usd_micros is None
    assert (
        await _owner_scalar(connection, select(func.count()).select_from(ProviderUsageBucket)) == 0
    )


async def test_a_slow_report_times_out_and_is_recorded(
    connection: AsyncConnection, sessions: Sessions, live: Settings
) -> None:
    report = FakeUsage()
    report.hang = True
    quick = live.model_copy(update={"usage_reconcile_timeout_seconds": 0.05})

    summary = await reconcile(sessions, report, quick, NOW)

    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.error_code) == (ReconciliationStatus.FAILED, "TIMEOUT")


async def test_a_cancelled_run_is_recorded_as_cancelled(
    connection: AsyncConnection, sessions: Sessions, live: Settings
) -> None:
    report = FakeUsage()
    report.hang = True
    task = asyncio.create_task(reconcile(sessions, report, live, NOW))
    await asyncio.wait_for(report.called.wait(), timeout=5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await connection.execute(text("RESET ROLE"))
    status = await connection.scalar(
        select(UsageReconciliationRun.error_code).order_by(UsageReconciliationRun.started_at.desc())
    )
    assert status == "CANCELLED"


async def test_too_many_billed_jobs_fail_the_run_before_confirming(
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    live: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute in (5, 6):
        await _billed(connection, world.a, H1 + timedelta(minutes=minute))
    monkeypatch.setattr(usage_reconciliation, "MAX_BILLED_JOBS", 2)

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, H1, 2, 5_600)]), live, NOW)

    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.error_code, run.jobs_confirmed) == (
        ReconciliationStatus.FAILED,
        "TOO_MANY_JOBS",
        0,
    )


async def test_the_balance_is_recorded_as_computed_never_as_a_console_figure(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    await _figure(connection, world.a, 20_000_000, NOW - timedelta(hours=30))
    await _billed(connection, world.a, H1 + timedelta(minutes=20))

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, H1, 1, 5_600)]), live, NOW)

    await _as_app(connection, world.a)
    record = (await connection.execute(select(UsageBalanceRecord))).one()
    entries = await connection.scalar(select(func.count()).select_from(ProviderBalanceEntry))
    assert record.run_id == summary.run_id
    assert record.basis is BalanceRecordBasis.COMPUTED
    assert (record.amount_usd_micros, record.billed_confirmed_usd_micros) == (
        20_000_000 - 5_600,
        5_600,
    )
    # Still dated by the console figure, so it shows as stale.
    assert (record.snapshot_as_of, record.stale) == (NOW - timedelta(hours=30), True)
    assert entries == 1
    assert await _records(connection, world.b) == 0


async def _as_app(conn: AsyncConnection, tenant: SeededTenant) -> None:
    # Tenant rows are read as the API role: a local owner may bypass RLS and see every tenant.
    await as_role(conn, APP_ROLE)
    await bind_test_tenant(conn, tenant.tenant_id)


async def _open_alerts(conn: AsyncConnection, tenant: SeededTenant) -> dict[BillingAlertKind, Any]:
    await _as_app(conn, tenant)
    rows = await conn.execute(select(BillingAlert).where(BillingAlert.cleared_at.is_(None)))
    return {row.kind: row for row in rows}


async def _records(conn: AsyncConnection, tenant: SeededTenant) -> int:
    await _as_app(conn, tenant)
    return int(await conn.scalar(select(func.count()).select_from(UsageBalanceRecord)) or 0)


async def test_alerts_open_once_and_clear_when_the_condition_goes(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    # $4 left (below $5) on a console figure 30 hours old, and a refusal for lack of funds.
    await _figure(connection, world.a, 4_000_000, NOW - timedelta(hours=30))
    await _billed(
        connection,
        world.a,
        NOW - timedelta(hours=2),
        provider_spend_state=SpendState.RELEASED,
        failure_code="PROVIDER_INSUFFICIENT_BALANCE",
    )

    await reconcile(sessions, FakeUsage(), live, NOW)
    await reconcile(sessions, FakeUsage(), live, NOW + timedelta(minutes=60))

    opened = await _open_alerts(connection, world.a)
    assert set(opened) == {
        BillingAlertKind.LOW_BALANCE,
        BillingAlertKind.STALE_SNAPSHOT,
        BillingAlertKind.RECHARGE_NEEDED,
    }
    assert opened[BillingAlertKind.LOW_BALANCE].amount_usd_micros == 4_000_000
    assert opened[BillingAlertKind.LOW_BALANCE].opened_at == NOW
    assert await _open_alerts(connection, world.b) == {}

    # Funds added and a fresh console figure recorded.
    await _figure(connection, world.a, 54_000_000, NOW + timedelta(hours=1))
    await reconcile(sessions, FakeUsage(), live, NOW + timedelta(hours=2))

    assert await _open_alerts(connection, world.a) == {}
    cleared = await connection.scalar(
        select(func.count())
        .select_from(BillingAlert)
        .where(BillingAlert.cleared_at == NOW + timedelta(hours=2))
    )
    assert cleared == 3


async def test_billed_jobs_left_unconfirmed_open_an_alert_but_reserve_jobs_do_not(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    await _billed(connection, world.a, NOW - timedelta(hours=7))
    await _billed(
        connection,
        world.a,
        NOW - timedelta(hours=7),
        model=STUDIO,
        provider_estimate_basis=EstimateBasis.RESERVE_CEILING,
    )
    # Token-priced at a dollar quote: stays estimated when it shares its hour, so no alert.
    await _billed(
        connection,
        world.a,
        NOW - timedelta(hours=7),
        model=STUDIO,
        provider_estimate_basis=EstimateBasis.QUOTE,
    )
    # Too recent to alert on.
    await _billed(connection, world.a, NOW - timedelta(hours=5))

    await reconcile(sessions, FakeUsage(), live, NOW)

    opened = await _open_alerts(connection, world.a)
    assert set(opened) == {BillingAlertKind.UNCONFIRMED_USAGE}
    assert opened[BillingAlertKind.UNCONFIRMED_USAGE].count == 1


async def test_one_tenants_failure_does_not_hold_back_the_others(
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    live: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for tenant in (world.a, world.b):
        await _figure(connection, tenant, 20_000_000, NOW - timedelta(hours=1))
    real = billing_alerts.evaluate

    async def failing_for_a(*args: Any, **kwargs: Any) -> None:
        if args[1] == world.a.tenant_id:
            raise RuntimeError("synthetic failure")
        await real(*args, **kwargs)

    monkeypatch.setattr(billing_alerts, "evaluate", failing_for_a)

    summary = await reconcile(sessions, FakeUsage(), live, NOW)

    run = await _run_row(connection, summary.run_id)
    assert (run.status, run.error_code) == (ReconciliationStatus.FAILED, "TENANT_STEP_FAILED")
    assert await _records(connection, world.b) == 1
    assert await _records(connection, world.a) == 0


async def test_a_lower_confirmed_cost_after_a_counter_reset_never_goes_below_zero(
    connection: AsyncConnection, world: World, sessions: Sessions, live: Settings
) -> None:
    await _billed(connection, world.a, H1 + timedelta(minutes=20))
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        update(ProviderSpend)
        .where(ProviderSpend.provider == PROVIDER)
        .values(committed_usd_micros=0)
    )

    summary = await reconcile(sessions, FakeUsage([_row(SOUL, H1, 1, 5_600)]), live, NOW)

    assert (await _run_row(connection, summary.run_id)).jobs_confirmed == 1
    assert await _committed(connection) == 0
