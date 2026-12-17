# Ad spend and results per campaign and ad, with freshness and pacing (NRC-54). Meta is faked
# (tests/meta_world.py) with a synthetic sandbox ad account; nothing here calls the real
# Marketing API, and every figure is synthetic.

import asyncio
import base64
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.config import Settings, get_settings
from app.core.crypto import TokenCipher
from app.core.errors import AdSpendSyncLeaseLostError, AdSpendSyncRunningError
from app.db.session import bind_tenant
from app.models import Membership, SocialSetAdAccount
from app.models.ad_spend import BudgetLevel, BudgetType, PacingState, SyncOutcome
from app.services import meta_graph as meta_graph_module
from app.services.ad_spend import (
    REPORT_SLICE_DAYS,
    Budget,
    LocalDay,
    Pacing,
    SyncResult,
    budget_spend,
    campaign_budget,
    coverage,
    evaluate_pacing,
    local_day,
    sync_lease,
    sync_social_set,
    to_major,
)
from app.services.alert_emails import queue_ad_alerts
from app.services.channel_accounts import MetaConfig, require_config
from app.services.meta_graph import (
    HttpMetaGraph,
    MetaAd,
    MetaAdSet,
    MetaCampaign,
    MetaGraphError,
    MetaReportTooLargeError,
    MetaThrottledError,
    read_usage,
)
from app.workers.ad_spend import AdSpendRunReport, _sync_one, due_sets, run_once
from tests.conftest import AuthHeaders, Sessions, World, _session, app_session, owner_sql
from tests.meta_world import (
    AWARENESS,
    AWARENESS_ADS,
    CLIENT_ACCOUNT,
    KEY,
    LEADS,
    LEADS_AD_SET,
    SANDBOX,
    USER_TOKEN,
    DayFigures,
    FakeAdsGraph,
    _as_owner,
    _callback,
    _config,
)

API = "/v1/marketing"
TABLES = ("ad_spend_syncs", "ad_campaigns", "ad_campaign_ads", "ad_daily_metrics")
CIPHER = TokenCipher(SecretStr(KEY))
Worker = Callable[[], Awaitable[AdSpendRunReport]]


@pytest.fixture
def meta_graph() -> FakeAdsGraph:
    return FakeAdsGraph()


@pytest.fixture
def config() -> list[MetaConfig | None]:
    return [_config()]


@pytest.fixture
def settings() -> list[Settings]:
    # Mutable holder: a test swaps in other settings before its requests.
    return [
        get_settings().model_copy(
            update={"ad_spend_sync_enabled": True, "ad_spend_manual_min_interval_seconds": 0}
        )
    ]


@pytest.fixture
def app_overrides(
    meta_graph: FakeAdsGraph, config: list[MetaConfig | None], settings: list[Settings]
) -> dict[Callable[..., object], Callable[..., object]]:
    return {
        get_meta_graph: lambda: meta_graph,
        get_meta_config: lambda: require_config(config[0]),
        get_settings: lambda: settings[0],
    }


@pytest.fixture
def worker(sessions: Sessions, meta_graph: FakeAdsGraph, settings: list[Settings]) -> Worker:
    # One run of the scheduled job (python -m app.workers.ad_spend), as marketing_worker.
    async def run() -> AdSpendRunReport:
        return await run_once(sessions, meta_graph, CIPHER, settings[0])

    return run


@pytest.fixture(autouse=True)
async def admins(connection: AsyncConnection, world: World) -> None:
    async with _as_owner(connection), _session(connection) as db:
        db.add_all(
            [
                Membership(tenant_id=world.a.tenant_id, user_sub="admin-a", roles=["admin"]),
                Membership(tenant_id=world.b.tenant_id, user_sub="admin-b", roles=["admin"]),
            ]
        )
        await db.commit()


async def _bind(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    set_id: str,
    account_id: str,
    sub: str = "admin-a",
) -> None:
    headers = auth(sub, tenant)
    started = await client.post(f"{API}/integrations/meta/ads/connect", headers=headers, json={})
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    await _callback(client, state=state, code="good-code")
    bound = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=headers,
        json={"connection_id": started.json()["connection_id"], "ad_account_id": account_id},
    )
    assert bound.status_code == 200, bound.text


async def _bound_set(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> str:
    created = await client.post(
        f"{API}/social-sets", headers=auth(sub, tenant), json={"name": f"Set {uuid4().hex[:6]}"}
    )
    assert created.status_code == 201, created.text
    set_id: str = created.json()["id"]
    await _bind(client, auth, tenant, set_id, SANDBOX.account_id, sub)
    return set_id


async def _ask(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, set_id: str
) -> httpx.Response:
    # An admin asks for a sync now (POST .../ad-spend/sync).
    return await client.post(
        f"{API}/social-sets/{set_id}/ad-spend/sync", headers=auth("admin-a", tenant)
    )


async def _summary(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    set_id: str,
    window: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", tenant),
        params=window or _yesterday(),
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _sync(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, set_id: str, worker: Worker
) -> dict[str, Any]:
    """Ask for a sync, run the scheduled job once, and return the set's freshness after it."""
    asked = await _ask(client, auth, tenant, set_id)
    assert asked.status_code == 202, asked.text
    await worker()
    freshness = (await _summary(client, auth, tenant, set_id))["freshness"]
    assert isinstance(freshness, dict)
    return freshness


def _yesterday() -> dict[str, str]:
    # A day every sync on the real clock has read (the account's today may still be yesterday in
    # UTC terms), so a default window never drifts out of what the fake syncs.
    day = str(datetime.now(UTC).date() - timedelta(days=1))
    return {"from_date": day, "to_date": day}


def _span(calls: list[tuple[str, date, date]]) -> tuple[set[str], date, date]:
    # The ad accounts and the whole window a sync's report slices read.
    return {c[0] for c in calls}, min(c[1] for c in calls), max(c[2] for c in calls)


def _week(freshness: dict[str, Any]) -> dict[str, str]:
    # The last 7 days the sync covered, in the ad account's time zone.
    last = date.fromisoformat(str(freshness["synced_to_date"]))
    return {"from_date": str(last - timedelta(days=6)), "to_date": str(last)}


async def _events(connection: AsyncConnection, tenant: UUID) -> list[tuple[str, dict[str, object]]]:
    rows = await owner_sql(
        connection,
        tenant,
        "SELECT action, details FROM social_access_events"
        " WHERE action IN ('AD_PACING_ALERT', 'AD_PACING_CLEARED') ORDER BY occurred_at, id",
    )
    return [(row.action, row.details) for row in rows]


async def _sync_row(connection: AsyncConnection, tenant: UUID, set_id: str | UUID) -> Any:
    (row,) = await owner_sql(
        connection,
        tenant,
        "SELECT last_outcome, last_error_code, last_trigger, last_synced_at, lease_until,"
        " consecutive_failures, next_attempt_at, manual_requested_at, synced_from_date,"
        " synced_to_date, next_attempt_at - now() AS wait"
        " FROM ad_spend_syncs WHERE social_set_id = :s",
        {"s": str(set_id)},
    )
    return row


async def _direct_sync(
    sessions: Sessions,
    tenant: UUID,
    set_id: str | UUID,
    graph: FakeAdsGraph,
    settings: Settings,
    now: datetime,
) -> SyncResult:
    # One sync as the worker runs it, at a chosen time.
    async with sessions() as db:
        await bind_tenant(db, tenant)
        return await sync_social_set(
            db, tenant, UUID(str(set_id)), graph=graph, cipher=CIPHER, settings=settings, now=now
        )


# ---- Asking for a sync, the scheduled job, and the reads


async def test_a_sync_shows_spend_results_status_and_freshness_per_campaign_and_ad(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    asked = await _ask(client, auth, tenant, set_id)

    # Asking reads nothing from Meta: the scheduled job does, and takes the set first.
    assert asked.status_code == 202, asked.text
    assert meta_graph.report_calls == []
    body = asked.json()
    assert body["freshness"]["status"] == "NEVER_SYNCED"
    assert datetime.fromisoformat(body["freshness"]["next_sync_after"]) <= datetime.now(UTC)
    meta_graph.max_report_days = REPORT_SLICE_DAYS  # a 90-day report would be too large
    report = await worker()
    assert report.outcomes[SyncOutcome.SUCCEEDED] == 1
    # The 90-day backfill, read in three 30-day slices, oldest first.
    accounts, since, until = _span(meta_graph.report_calls)
    assert (accounts, (until - since).days + 1) == ({SANDBOX.account_id}, 90)
    assert [(c[2] - c[1]).days + 1 for c in meta_graph.report_calls] == [30, 30, 30]
    assert [c[1] for c in meta_graph.report_calls] == sorted(c[1] for c in meta_graph.report_calls)
    row = await _sync_row(connection, tenant, set_id)
    assert (row.last_trigger, row.manual_requested_at, row.lease_until) == ("MANUAL", None, None)

    week = _week((await _summary(client, auth, tenant, set_id))["freshness"])
    headers = auth("admin-a", tenant)
    summary = await client.get(f"{API}/social-sets/{set_id}/ad-spend", headers=headers, params=week)
    campaigns = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns", headers=headers, params=week
    )
    ads = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns/{AWARENESS.campaign_id}/ads",
        headers=headers,
        params=week,
    )

    assert [r.status_code for r in (summary, campaigns, ads)] == [200] * 3
    data = summary.json()
    assert (data["ad_account_id"], data["currency"], data["window"]["time_zone"]) == (
        SANDBOX.account_id,
        "USD",
        "America/New_York",
    )
    # 7 days of $12.50, 1,000 impressions, 40 clicks and 3 results.
    assert data["totals"] == {
        "spend": "87.50",
        "impressions": 7000,
        "clicks": 280,
        "results": 21,
        "cost_per_result": "4.17",
    }
    assert [day["synced"] for day in data["daily"]] == [True] * 7
    assert data["daily"][0]["metrics"]["spend"] == "12.50"
    fresh = data["freshness"]
    assert fresh["source"] == "meta_ads_insights"
    assert (fresh["status"], fresh["covers_window"], fresh["complete"]) == ("FRESH", True, False)
    assert (fresh["last_trigger"], fresh["last_outcome"]) == ("MANUAL", "SUCCEEDED")
    assert fresh["last_synced_at"] is not None
    assert fresh["last_error_code"] is None
    assert fresh["sync_paused_reason"] is None
    assert data["campaigns"] == 2
    # NRC-54: no figure is pending any more; these campaigns have no ad run with a campaign
    # code, so nothing is reported for them (never zeros).
    assert data["pending"] == []
    assert data["recruitment"]["status"] == "NOT_REPORTED"
    assert data["recruitment"]["enrolled"] is None

    by_id = {c["meta_campaign_id"]: c for c in campaigns.json()["items"]}
    awareness, leads = by_id[AWARENESS.campaign_id], by_id[LEADS.campaign_id]
    assert (awareness["effective_status"], awareness["objective"]) == (
        "ACTIVE",
        "OUTCOME_AWARENESS",
    )
    assert awareness["budget"]["type"] == "DAILY"
    assert (awareness["budget"]["level"], awareness["budget"]["amount"]) == ("CAMPAIGN", "50.00")
    assert awareness["lifetime_spend"] == "400.00"
    assert awareness["metrics"]["spend"] == "87.50"
    # This sync runs on the real clock: $12.50 against a $50.00 daily budget is AHEAD (an alert)
    # in the first five hours of the account's day and ON_TRACK after. Pacing at fixed times is
    # tested below with a chosen `now`.
    ahead = awareness["pacing"]["state"] == "AHEAD"
    assert awareness["pacing"]["state"] in ("ON_TRACK", "AHEAD")
    assert (awareness["pacing"]["alert"], data["pacing_alert_count"]) == (ahead, int(ahead))
    # The paused campaign's lifetime budget is on its ad set: $1,500.00.
    assert (leads["effective_status"], leads["budget"]["type"], leads["budget"]["level"]) == (
        "PAUSED",
        "LIFETIME",
        "AD_SET",
    )
    assert leads["budget"]["amount"] == "1500.00"
    assert (leads["pacing"]["state"], leads["pacing"]["alert"]) == ("NOT_RUNNING", False)
    assert leads["metrics"] == {
        "spend": "0.00",
        "impressions": 0,
        "clicks": 0,
        "results": None,
        "cost_per_result": None,
    }

    ad_rows = {a["meta_ad_id"]: a for a in ads.json()["items"]}
    assert set(ad_rows) == {ad.ad_id for ad in AWARENESS_ADS}
    first = ad_rows[AWARENESS_ADS[0].ad_id]
    assert (first["effective_status"], first["meta_adset_id"]) == ("ACTIVE", "120000000000202")
    assert first["metrics"]["spend"] == "70.00"
    assert first["metrics"]["results"] == 14
    assert first["recruitment"]["status"] == "NOT_REPORTED"
    assert awareness["recruitment"]["cost_per_enrolled"] is None
    for response in (asked, summary, campaigns, ads):
        assert USER_TOKEN not in response.text


async def test_syncing_again_overwrites_the_days_it_reads_and_never_double_counts(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    first = await _sync(client, auth, tenant, set_id, worker)
    rows_before = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_daily_metrics")

    # Meta revises the figures (attribution settles), and repeats rows across pages; the same
    # sync runs again.
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("20.00"), 1500, 50, 4)
    meta_graph.repeat_rows = True
    await _sync(client, auth, tenant, set_id, worker)

    (_, since, until) = meta_graph.report_calls[-1]
    assert (until - since).days + 1 == 28  # AD_SPEND_SYNC_LOOKBACK_DAYS
    rows_after = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_daily_metrics")
    assert rows_after[0].n == rows_before[0].n  # replaced, not added
    week = await _summary(client, auth, tenant, set_id, _week(first))
    assert week["totals"]["spend"] == "140.00"  # 7 x 20.00
    # Days older than the lookback were not read again and keep their figures.
    synced_to = date.fromisoformat(str(first["synced_to_date"]))
    old = str(synced_to - timedelta(days=40))
    older = await _summary(client, auth, tenant, set_id, {"from_date": old, "to_date": old})
    assert older["totals"]["spend"] == "12.50"
    assert older["freshness"]["complete"] is True


@pytest.mark.parametrize(
    ("error", "code", "outcome"),
    [
        (MetaGraphError("Service temporarily unavailable", code=2), "META_ERROR", "FAILED"),
        (MetaGraphError("Error validating access token", code=190), "TOKEN_INVALID", "FAILED"),
        (
            MetaThrottledError("User request limit reached", code=17, regain_seconds=1800),
            "THROTTLED",
            "THROTTLED",
        ),
        (MetaReportTooLargeError("More than 100 pages"), "REPORT_TOO_LARGE", "FAILED"),
    ],
)
async def test_a_failed_sync_records_why_and_keeps_the_last_good_figures(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    error: MetaGraphError,
    code: str,
    outcome: str,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    good = await _sync(client, auth, tenant, set_id, worker)
    meta_graph.report_error = error

    await _sync(client, auth, tenant, set_id, worker)
    data = await _summary(client, auth, tenant, set_id, _week(good))

    assert data["totals"]["spend"] == "87.50"  # untouched
    fresh = data["freshness"]
    assert isinstance(fresh, dict)
    assert (fresh["last_outcome"], fresh["last_error_code"]) == (outcome, code)
    assert fresh["last_synced_at"] == good["last_synced_at"]
    assert fresh["last_attempt_at"] != fresh["last_synced_at"]
    retry_at = datetime.fromisoformat(fresh["next_sync_after"])
    assert retry_at > datetime.now(UTC)
    if outcome == "THROTTLED":
        # Meta's estimate (30 minutes) is waited out, and asking again is refused until then.
        assert retry_at >= datetime.now(UTC) + timedelta(seconds=1700)
        again = await _ask(client, auth, tenant, set_id)
        assert again.status_code == 429
        assert again.json()["code"] == "AD_SPEND_SYNC_TOO_SOON"
        assert again.json()["retryable"] is True


async def test_asking_again_moments_later_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, settings: list[Settings]
) -> None:
    settings[0] = settings[0].model_copy(update={"ad_spend_manual_min_interval_seconds": 300})
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    first = await _ask(client, auth, tenant, set_id)
    second = await _ask(client, auth, tenant, set_id)

    assert (first.status_code, second.status_code) == (202, 429)
    retry_at = datetime.fromisoformat(second.json()["details"]["retry_after_at"])
    assert timedelta(seconds=290) < retry_at - datetime.now(UTC) <= timedelta(seconds=300)


async def test_a_running_sync_holds_the_set(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id, worker)
    await owner_sql(
        connection,
        tenant,
        "UPDATE ad_spend_syncs SET lease_until = now() + interval '5 minutes'",
    )

    held = await _ask(client, auth, tenant, set_id)

    assert held.status_code == 409
    assert held.json()["code"] == "AD_SPEND_SYNC_RUNNING"


async def test_a_sync_that_outlived_its_lease_writes_nothing_over_the_newer_one(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    start = datetime.now(UTC) - timedelta(hours=2)
    late = start + sync_lease(settings[0]) + timedelta(minutes=1)
    newer = FakeAdsGraph()
    newer.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("99.00"), 10, 1, 1)
    took_over: list[SyncResult] = []

    async def take_over() -> None:
        # The first sync's lease ran out while Meta was answering; another sync takes the set.
        took_over.append(await _direct_sync(sessions, tenant, set_id, newer, settings[0], late))

    meta_graph.during_report = take_over

    with pytest.raises(AdSpendSyncLeaseLostError):
        await _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], start)

    assert [r.outcome for r in took_over] == [SyncOutcome.SUCCEEDED]
    spends = await owner_sql(
        connection,
        tenant,
        "SELECT DISTINCT spend FROM ad_daily_metrics WHERE level = 'CAMPAIGN'"
        " AND meta_object_id = :c",
        {"c": AWARENESS.campaign_id},
    )
    assert [r.spend for r in spends] == [Decimal("99.0000")]  # the newer figures only
    row = await _sync_row(connection, tenant, set_id)
    assert (row.last_synced_at, row.lease_until, row.last_outcome) == (late, None, "SUCCEEDED")


async def test_two_syncs_of_one_set_never_run_at_once(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    now = datetime.now(UTC)
    second = FakeAdsGraph()
    refused: list[Exception] = []

    async def claim_too() -> None:
        try:
            await _direct_sync(sessions, tenant, set_id, second, settings[0], now)
        except AdSpendSyncRunningError as error:
            refused.append(error)

    meta_graph.during_report = claim_too

    first = await _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], now)

    assert first.outcome is SyncOutcome.SUCCEEDED
    assert [type(e) for e in refused] == [AdSpendSyncRunningError]
    assert second.report_calls == []
    assert (await _sync_row(connection, tenant, set_id)).lease_until is None


@pytest.mark.parametrize("outcome", ["synced", "throttled"])
async def test_a_run_never_claims_a_set_that_is_no_longer_due(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
    worker: Worker,
    outcome: str,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    # A slow run lists the set; another run syncs it (or is throttled) before the slow one gets
    # to it.
    listed = await due_sets(sessions, settings[0].ad_spend_sync_batch_size)
    if outcome == "throttled":
        meta_graph.report_error = MetaThrottledError("Too many calls", code=17, regain_seconds=600)
    other = await worker()
    after_other = len(meta_graph.report_calls)
    meta_graph.report_error = None

    slow = AdSpendRunReport()
    for t, s in listed:
        await _sync_one(sessions, meta_graph, CIPHER, settings[0], slow, t, s, None)

    assert listed == [(tenant, UUID(set_id))]
    assert sum(other.outcomes.values()) == 1
    assert (slow.skipped, slow.errors, sum(slow.outcomes.values())) == (1, 0, 0)
    assert len(meta_graph.report_calls) == after_other  # Meta not called again
    row = await _sync_row(connection, tenant, set_id)
    assert row.last_outcome == ("SUCCEEDED" if outcome == "synced" else "THROTTLED")
    assert row.lease_until is None


async def test_a_set_unbound_after_listing_is_skipped(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    await _bound_set(client, auth, tenant)
    listed = await due_sets(sessions, settings[0].ad_spend_sync_batch_size)
    await owner_sql(connection, tenant, "DELETE FROM social_set_ad_accounts")

    run = AdSpendRunReport()
    for t, s in listed:
        await _sync_one(sessions, meta_graph, CIPHER, settings[0], run, t, s, None)

    assert len(listed) == 1
    assert (run.skipped, run.errors, sum(run.outcomes.values())) == (1, 0, 0)
    assert meta_graph.report_calls == []


async def test_a_cancelled_sync_frees_its_set_and_keeps_the_last_good_figures(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    good = await _sync(client, auth, tenant, set_id, worker)
    asked = await _ask(client, auth, tenant, set_id)
    reading = asyncio.Event()

    async def hang() -> None:
        # Meta is still answering when the job is told to stop.
        reading.set()
        await asyncio.sleep(3600)

    meta_graph.during_report = hang
    sync = asyncio.create_task(
        _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], datetime.now(UTC))
    )
    await reading.wait()
    sync.cancel()

    with pytest.raises(asyncio.CancelledError):
        await sync
    row = await _sync_row(connection, tenant, set_id)
    data = await _summary(client, auth, tenant, set_id, _week(good))

    assert asked.status_code == 202
    assert (row.last_outcome, row.last_error_code, row.lease_until) == (
        "FAILED",
        "CANCELLED",
        None,
    )
    assert data["totals"]["spend"] == "87.50"  # last good figures
    assert (await _ask(client, auth, tenant, set_id)).status_code == 202  # free again


async def test_sigterm_gives_the_running_sync_a_grace_then_cancels_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    await _bound_set(client, auth, tenant)
    await _bound_set(client, auth, tenant)  # due too; never started after the signal
    stop = asyncio.Event()

    async def signal_then_hang() -> None:
        stop.set()  # SIGTERM while Meta is answering
        await asyncio.sleep(3600)

    meta_graph.during_report = signal_then_hang
    quick = settings[0].model_copy(update={"ad_spend_stop_grace_seconds": 0.05})

    report = await asyncio.wait_for(
        run_once(sessions, meta_graph, CIPHER, quick, stop=stop), timeout=10
    )

    assert (report.cancelled, report.errors, sum(report.outcomes.values())) == (1, 0, 0)
    assert len(meta_graph.report_calls) == 1  # the second set was never read
    rows = await owner_sql(
        connection, tenant, "SELECT last_error_code, lease_until FROM ad_spend_syncs"
    )
    assert [(r.last_error_code, r.lease_until) for r in rows] == [("CANCELLED", None)]


async def test_a_long_window_is_read_in_slices_under_the_report_cap(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    # Meta refuses any report over 30 days; the 90-day backfill still syncs.
    meta_graph.max_report_days = REPORT_SLICE_DAYS

    fresh = await _sync(client, auth, tenant, set_id, worker)

    assert len(meta_graph.report_calls) == 3
    assert fresh["status"] == "FRESH"
    row = await _sync_row(connection, tenant, set_id)
    assert (row.synced_to_date - row.synced_from_date).days + 1 == 90


async def test_a_report_still_too_large_is_explained_and_not_retried_in_a_loop(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    meta_graph.max_report_days = 20  # even one slice is too large

    first = await worker()
    calls = len(meta_graph.report_calls)
    second = await worker()
    row = await _sync_row(connection, tenant, set_id)
    summary = await _summary(client, auth, tenant, set_id)

    assert first.outcomes[SyncOutcome.FAILED] == 1
    assert (sum(second.outcomes.values()), len(meta_graph.report_calls)) == (0, calls)
    assert (row.last_outcome, row.last_error_code, row.lease_until) == (
        "FAILED",
        "REPORT_TOO_LARGE",
        None,
    )
    longest = timedelta(seconds=settings[0].ad_spend_retry_max_seconds)
    assert abs(row.wait - longest) < timedelta(minutes=1)
    message = summary["freshness"]["last_error_message"]
    (_, since, until) = meta_graph.report_calls[0]
    assert str(since) in message
    assert str(until) in message


async def test_a_set_bound_to_another_ad_account_starts_its_coverage_again(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id, worker)

    await _bind(client, auth, tenant, set_id, CLIENT_ACCOUNT.account_id)
    before = await _summary(client, auth, tenant, set_id)
    read_before = len(meta_graph.report_calls)
    report = await worker()  # due at once, without being asked
    after = await _summary(client, auth, tenant, set_id)

    assert before["freshness"]["status"] == "NEVER_SYNCED"
    assert (before["ad_account_id"], before["currency"]) == (CLIENT_ACCOUNT.account_id, "EUR")
    assert report.outcomes[SyncOutcome.SUCCEEDED] == 1
    accounts, since, until = _span(meta_graph.report_calls[read_before:])
    # The full backfill, not the lookback.
    assert (accounts, (until - since).days + 1) == ({CLIENT_ACCOUNT.account_id}, 90)
    row = await _sync_row(connection, tenant, set_id)
    assert (row.synced_from_date, row.synced_to_date) == (since, until)
    assert after["freshness"]["status"] == "FRESH"


async def test_days_missed_for_longer_than_the_backfill_are_not_shown_as_synced(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    start = datetime(2026, 6, 1, 16, tzinfo=UTC)
    await _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], start)
    first_day = {"from_date": "2026-06-01", "to_date": "2026-06-01"}
    stored = await _summary(client, auth, tenant, set_id, first_day)
    read_before = len(meta_graph.report_calls)

    # Not synced for 150 days: the next sync reads the backfill (90 days) only.
    await _direct_sync(
        sessions, tenant, set_id, meta_graph, settings[0], start + timedelta(days=150)
    )
    gap = await _summary(
        client, auth, tenant, set_id, {"from_date": "2026-06-20", "to_date": "2026-06-21"}
    )
    old = await _summary(client, auth, tenant, set_id, first_day)

    _, since, _ = _span(meta_graph.report_calls[read_before:])
    assert gap["freshness"]["synced_from_date"] == str(since)
    assert [(d["synced"], d["metrics"]) for d in gap["daily"]] == [(False, None)] * 2
    assert gap["freshness"]["covers_window"] is False
    # 1 June's figures are still stored but no longer covered: they are not added in.
    assert stored["totals"]["spend"] == "12.50"
    assert old["totals"]["spend"] == "0.00"
    assert old["daily"][0]["synced"] is False


async def test_hundreds_of_campaigns_and_ads_are_stored_once_each(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    # More rows than one statement can carry (asyncpg: 32,767 parameters; 23 per campaign, 13
    # per ad), and Meta repeating some of them across pages.
    many_campaigns = [
        MetaCampaign(
            campaign_id=str(130000000000000 + n),
            name=f"Synthetic campaign {n}",
            objective="OUTCOME_LEADS",
            status="PAUSED",
            effective_status="PAUSED",
            daily_budget=None,
            lifetime_budget=None,
            start_time=None,
            stop_time=None,
        )
        for n in range(1500)
    ]
    many_ads = [
        MetaAd(
            ad_id=str(140000000000000 + n),
            name=f"Synthetic ad {n}",
            campaign_id=many_campaigns[n % 1500].campaign_id,
            adset_id=None,
            status="PAUSED",
            effective_status="PAUSED",
        )
        for n in range(2600)
    ]
    renamed = replace(AWARENESS, name="Renamed on page 2")
    meta_graph.campaigns = [AWARENESS, LEADS, *many_campaigns, renamed]
    meta_graph.ads = [*AWARENESS_ADS, *many_ads]
    meta_graph.repeat_rows = True
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    await _sync(client, auth, tenant, set_id, worker)

    (campaigns,) = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_campaigns")
    (ads,) = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_campaign_ads")
    (name,) = await owner_sql(
        connection,
        tenant,
        "SELECT name FROM ad_campaigns WHERE meta_campaign_id = :c",
        {"c": AWARENESS.campaign_id},
    )
    summary = await _summary(client, auth, tenant, set_id)
    assert (campaigns.n, ads.n, name.name) == (1502, 2602, "Renamed on page 2")
    assert summary["campaigns"] == 1502
    assert summary["totals"]["spend"] == "12.50"  # one day, once


async def test_spend_running_ahead_of_budget_raises_a_pacing_alert_and_clears_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    # $80 today against a $50 daily budget: over budget at any time of day.
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)

    with caplog.at_level(logging.WARNING, logger="app.services.ad_spend"):
        fresh = await _sync(client, auth, tenant, set_id, worker)
    summary = await _summary(client, auth, tenant, set_id, _week(fresh))

    assert summary["pacing_alert_count"] == 1
    (alert,) = summary["pacing_alerts"]
    assert alert["meta_campaign_id"] == AWARENESS.campaign_id
    pacing = alert["pacing"]
    assert (pacing["state"], pacing["alert"], pacing["actual_spend"]) == (
        "OVER_BUDGET",
        True,
        "80.00",
    )
    assert Decimal(pacing["ratio"]) >= Decimal(1)
    assert pacing["tolerance_pct"] == 20
    assert any("ad pacing alert" in r.getMessage() for r in caplog.records)
    assert [action for action, _ in await _events(connection, tenant)] == ["AD_PACING_ALERT"]

    # Spend drops back under the prorated budget: the alert clears, once.
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("0.50"), 90, 3, 0)
    await _sync(client, auth, tenant, set_id, worker)
    await _sync(client, auth, tenant, set_id, worker)

    events = await _events(connection, tenant)
    assert [action for action, _ in events] == ["AD_PACING_ALERT", "AD_PACING_CLEARED"]
    details = events[0][1]
    assert (details["meta_campaign_id"], details["to_state"], details["currency"]) == (
        AWARENESS.campaign_id,
        "OVER_BUDGET",
        "USD",
    )


def _disapproved(ad_id: str, *reasons: str) -> MetaAd:
    return MetaAd(
        ad_id=ad_id,
        name=f"Synthetic ad {ad_id}",
        campaign_id=AWARENESS.campaign_id,
        adset_id=None,
        status="ACTIVE",
        effective_status="DISAPPROVED",
        reasons=reasons,
    )


async def _policy_alerts(connection: AsyncConnection, tenant: UUID) -> list[Any]:
    return list(
        await owner_sql(
            connection,
            tenant,
            "SELECT meta_ad_id, ad_name, reasons, social_set_id, resolved_at, dismissed_at,"
            " dismissed_by, opened_at, last_seen_at FROM policy_alerts ORDER BY meta_ad_id",
        )
    )


async def test_disapproved_ads_open_one_alert_each_and_syncing_again_adds_none(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    # Two disapproved ads in one sync (each opens its own alert) next to the approved ones.
    first_ad = _disapproved("120000000000401", "policy: Ad was rejected for health claims")
    second_ad = _disapproved("120000000000402", "policy: Prohibited content", "placement: Story")
    meta_graph.ads = [*AWARENESS_ADS, first_ad, second_ad]
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    await _sync(client, auth, tenant, set_id, worker)

    first, second = await _policy_alerts(connection, tenant)
    assert (first.meta_ad_id, first.ad_name, first.reasons) == (
        first_ad.ad_id,
        first_ad.name,
        ["policy: Ad was rejected for health claims"],
    )
    assert (second.meta_ad_id, second.reasons) == (
        second_ad.ad_id,
        ["policy: Prohibited content", "placement: Story"],
    )
    assert str(first.social_set_id) == set_id
    assert (first.resolved_at, first.dismissed_at, first.dismissed_by) == (None, None, None)

    # A login dismisses the first alert; the next sync still sees both ads disapproved. Nothing is
    # added, the dismissal holds, and the alert is refreshed (reasons, last seen).
    dismissed = await owner_sql(
        connection,
        tenant,
        "UPDATE policy_alerts SET dismissed_at = now(), dismissed_by = 'admin-a'"
        " WHERE meta_ad_id = :a RETURNING id",
        {"a": first_ad.ad_id},
    )
    assert len(dismissed) == 1
    meta_graph.ads = [
        *AWARENESS_ADS,
        replace(first_ad, reasons=("policy: Reworded by Meta",)),
        second_ad,
    ]
    await _sync(client, auth, tenant, set_id, worker)

    again_first, again_second = await _policy_alerts(connection, tenant)
    assert again_first.reasons == ["policy: Reworded by Meta"]
    assert (again_first.dismissed_by, again_first.opened_at) == ("admin-a", first.opened_at)
    assert again_first.last_seen_at > first.last_seen_at
    assert (again_second.dismissed_at, again_second.opened_at) == (None, second.opened_at)


async def test_an_alert_resolves_when_meta_accepts_the_ad_and_reopens_if_it_disapproves_again(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    ad = _disapproved("120000000000401", "policy: Ad was rejected")
    meta_graph.ads = [*AWARENESS_ADS, ad]
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id, worker)
    await owner_sql(
        connection,
        tenant,
        "UPDATE policy_alerts SET dismissed_at = now(), dismissed_by = 'admin-a' RETURNING id",
    )

    before_resolve = await _policy_alerts(connection, tenant)
    # Meta accepts the ad after an appeal: the alert is resolved, and kept (not deleted).
    meta_graph.ads = [*AWARENESS_ADS, replace(ad, effective_status="ACTIVE", reasons=())]
    await _sync(client, auth, tenant, set_id, worker)
    (resolved_before,) = before_resolve
    (resolved,) = await _policy_alerts(connection, tenant)
    assert resolved.resolved_at is not None
    assert resolved.dismissed_by == "admin-a"

    # An ad Meta no longer lists does not resolve or change anything.
    meta_graph.ads = list(AWARENESS_ADS)
    await _sync(client, auth, tenant, set_id, worker)
    (unlisted,) = await _policy_alerts(connection, tenant)
    assert unlisted.resolved_at == resolved.resolved_at

    # Meta disapproves it again for another reason: the same row opens again, undismissed.
    meta_graph.ads = [*AWARENESS_ADS, replace(ad, reasons=("policy: A new reason",))]
    await _sync(client, auth, tenant, set_id, worker)
    (reopened,) = await _policy_alerts(connection, tenant)
    assert (reopened.resolved_at, reopened.dismissed_at, reopened.dismissed_by) == (
        None,
        None,
        None,
    )
    assert reopened.reasons == ["policy: A new reason"]
    # opened_at is the list's paging key, so a reopened alert keeps its place.
    assert reopened.opened_at == resolved.opened_at
    # Resolving did not move last_seen_at: it still dates Meta's last disapproval.
    assert resolved.last_seen_at == resolved_before.last_seen_at


@pytest.mark.parametrize("status", ["PENDING_REVIEW", "IN_PROCESS", "PAUSED", "WITH_ISSUES"])
async def test_an_alert_stays_open_while_the_ad_is_not_active_on_meta(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    status: str,
) -> None:
    ad = _disapproved("120000000000403", "policy: Ad was rejected")
    meta_graph.ads = [*AWARENESS_ADS, ad]
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id, worker)

    # The ad was edited and is back in review (or paused): Meta has not accepted it.
    meta_graph.ads = [*AWARENESS_ADS, replace(ad, effective_status=status)]
    await _sync(client, auth, tenant, set_id, worker)

    (alert,) = await _policy_alerts(connection, tenant)
    assert alert.resolved_at is None


async def test_two_social_sets_on_one_ad_account_keep_the_alert_on_the_first_set(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    meta_graph.ads = [*AWARENESS_ADS, _disapproved("120000000000404", "policy: Rejected")]
    tenant = world.a.tenant_id
    first_set = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, first_set, worker)
    second_set = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, second_set, worker)

    (alert,) = await _policy_alerts(connection, tenant)
    assert str(alert.social_set_id) == first_set


async def test_a_failing_alert_write_is_logged_and_the_spend_sync_still_succeeds(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing(db: AsyncSession, *_: object) -> int:
        await db.execute(text("SELECT 1 / 0"))
        return 0

    monkeypatch.setattr("app.services.ad_spend.record_disapprovals", failing)
    meta_graph.ads = [*AWARENESS_ADS, _disapproved("120000000000405", "policy: Rejected")]
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    with caplog.at_level(logging.ERROR, logger="app.services.ad_spend"):
        freshness = await _sync(client, auth, tenant, set_id, worker)

    assert freshness["last_outcome"] == SyncOutcome.SUCCEEDED
    assert await _policy_alerts(connection, tenant) == []
    assert any(
        "policy alert write failed" in r.getMessage() and "sqlstate=22012" in r.getMessage()
        for r in caplog.records
    )


# ---- Alert emails queued by the sync (NRC-100)


async def _queued(connection: AsyncConnection, tenant: UUID) -> list[dict[str, Any]]:
    # The alert email events, most ads first (a test is one transaction, so created_at is the same
    # for all of them), with the alerts' Meta ad ids for readable asserts.
    rows = await owner_sql(
        connection,
        tenant,
        "SELECT job_id, payload, (SELECT coalesce(jsonb_agg(a.meta_ad_id ORDER BY a.meta_ad_id),"
        " '[]') FROM policy_alerts a WHERE e.payload->'policy_alert_ids' ? a.id::text) AS ads"
        " FROM outbox_events e WHERE event_type = 'alert_email.send'",
    )
    assert all(row.job_id is None for row in rows)
    return sorted(({**row.payload, "ads": row.ads} for row in rows), key=lambda e: -len(e["ads"]))


def _spend_on_track(graph: FakeAdsGraph) -> None:
    # The fake's usual $12.50 a day is ahead of a $50 budget early in the day: too little to be
    # ahead at any hour, so these tests don't depend on when they run.
    graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("0.50"), 90, 3, 0)


async def test_one_email_is_queued_for_everything_new_in_a_sync_and_none_for_what_is_known(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    rejected = [_disapproved(f"1200000000005{n:02}", "policy: Rejected") for n in range(40)]
    meta_graph.ads = [*AWARENESS_ADS, *rejected]
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    await _sync(client, auth, tenant, set_id, worker)
    (queued,) = await _queued(connection, tenant)
    assert (queued["kind"], queued["social_set_id"], queued["ad_account_id"]) == (
        "ads",
        set_id,
        SANDBOX.account_id,
    )
    assert queued["ads"] == sorted(ad.ad_id for ad in rejected)
    assert queued["meta_campaign_ids"] == [AWARENESS.campaign_id]

    # The same ads and the same overspend an hour later: nothing new, no email.
    await _sync(client, auth, tenant, set_id, worker)
    assert len(await _queued(connection, tenant)) == 1

    # One more rejected ad: the next email names only that one.
    meta_graph.ads = [*meta_graph.ads, _disapproved("120000000000599", "policy: Rejected")]
    await _sync(client, auth, tenant, set_id, worker)
    _, second = await _queued(connection, tenant)
    assert (second["ads"], second["meta_campaign_ids"]) == (["120000000000599"], [])


async def test_a_reopened_alert_is_emailed_again_and_a_resolved_one_is_not(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    _spend_on_track(meta_graph)
    ad = _disapproved("120000000000401", "policy: Rejected")
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    counts = []
    for status in ("DISAPPROVED", "ACTIVE", "DISAPPROVED"):
        meta_graph.ads = [*AWARENESS_ADS, replace(ad, effective_status=status)]
        await _sync(client, auth, tenant, set_id, worker)
        counts.append(len(await _queued(connection, tenant)))

    assert counts == [1, 1, 2]


async def test_two_social_sets_on_one_ad_account_email_a_rejected_ad_once(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    _spend_on_track(meta_graph)
    meta_graph.ads = [*AWARENESS_ADS, _disapproved("120000000000404", "policy: Rejected")]
    tenant = world.a.tenant_id
    for _ in range(2):
        await _sync(client, auth, tenant, await _bound_set(client, auth, tenant), worker)

    (queued,) = await _queued(connection, tenant)
    assert queued["ads"] == ["120000000000404"]


async def test_a_campaign_flipping_ahead_of_budget_is_emailed_once_a_day_and_over_budget_always(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    async def sync_at(now: datetime, spend: str) -> int:
        meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal(spend), 9000, 300, 5)
        await owner_sql(
            connection,
            tenant,
            "UPDATE ad_spend_syncs SET next_attempt_at = NULL, last_synced_at = NULL"
            " WHERE social_set_id = :s RETURNING social_set_id",
            {"s": set_id},
        )
        result = await _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], now)
        assert result.outcome is SyncOutcome.SUCCEEDED
        return len(await _queued(connection, tenant))

    # $50 a day. At noon $49 is ahead and $1 is on track; more than $50 is over budget.
    noon = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
    assert await sync_at(noon, "49.00") == 1
    assert await sync_at(noon + timedelta(hours=1), "1.00") == 1
    assert await sync_at(noon + timedelta(hours=2), "49.00") == 1
    assert await sync_at(noon + timedelta(hours=3), "51.00") == 2
    # A day after the last email, running ahead again is news.
    assert await sync_at(noon + timedelta(hours=26), "1.00") == 2
    assert await sync_at(noon + timedelta(hours=27), "49.00") == 3


async def test_a_failing_email_queue_keeps_the_sync_and_the_alert_and_the_next_sync_queues_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _spend_on_track(meta_graph)

    async def failing(db: AsyncSession, account: SocialSetAdAccount, now: datetime) -> bool:
        # After the claim, so the savepoint must undo it.
        await queue_ad_alerts(db, account, now)
        await db.execute(text("SELECT 1 / 0"))
        return True

    meta_graph.ads = [*AWARENESS_ADS, _disapproved("120000000000405", "policy: Rejected")]
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.ad_spend.queue_ad_alerts", failing)
        with caplog.at_level(logging.ERROR, logger="app.services.ad_spend"):
            freshness = await _sync(client, auth, tenant, set_id, worker)

    assert freshness["last_outcome"] == SyncOutcome.SUCCEEDED
    assert len(await _policy_alerts(connection, tenant)) == 1
    assert await _queued(connection, tenant) == []
    assert any(
        "alert email not queued" in r.getMessage() and "sqlstate=22012" in r.getMessage()
        for r in caplog.records
    )

    await _sync(client, auth, tenant, set_id, worker)
    (queued,) = await _queued(connection, tenant)
    assert queued["ads"] == ["120000000000405"]


@pytest.mark.parametrize("spend", ["80.00", "ahead"])
async def test_a_campaign_email_that_failed_to_queue_is_queued_by_the_next_unchanged_sync(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
    spend: str,
) -> None:
    # The state change is saved although the email was not queued, so the next sync sees no change.
    async def failing(db: AsyncSession, account: SocialSetAdAccount, now: datetime) -> bool:
        await queue_ad_alerts(db, account, now)
        await db.execute(text("SELECT 1 / 0"))
        return True

    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    # $50 a day, at noon: $80 is over budget, $49 is ahead of it.
    amount = Decimal("49.00") if spend == "ahead" else Decimal(spend)
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(amount, 9000, 300, 5)
    noon = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)

    async def sync_at(now: datetime) -> list[dict[str, Any]]:
        await owner_sql(
            connection,
            tenant,
            "UPDATE ad_spend_syncs SET next_attempt_at = NULL, last_synced_at = NULL"
            " WHERE social_set_id = :s RETURNING social_set_id",
            {"s": set_id},
        )
        result = await _direct_sync(sessions, tenant, set_id, meta_graph, settings[0], now)
        assert result.outcome is SyncOutcome.SUCCEEDED
        return await _queued(connection, tenant)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.ad_spend.queue_ad_alerts", failing)
        assert await sync_at(noon) == []

    (queued,) = await sync_at(noon + timedelta(minutes=5))
    assert queued["meta_campaign_ids"] == [AWARENESS.campaign_id]
    # And only once.
    assert await sync_at(noon + timedelta(minutes=10)) == [queued]


async def test_an_owed_campaign_email_is_dropped_when_the_campaign_is_back_on_track(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    async def failing(*_: object) -> bool:
        raise SQLAlchemyError("synthetic failure")

    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.services.ad_spend.queue_ad_alerts", failing)
        await _sync(client, auth, tenant, set_id, worker)

    _spend_on_track(meta_graph)
    await _sync(client, auth, tenant, set_id, worker)

    assert await _queued(connection, tenant) == []


async def test_no_alert_opens_for_ads_meta_does_not_disapprove(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    await _sync(client, auth, tenant, set_id, worker)

    assert await _policy_alerts(connection, tenant) == []


async def test_the_ads_listing_reads_metas_review_feedback_as_short_reasons() -> None:
    long_reason = "x" * 500
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v26.0/act_900000000000001/")
        if path != "ads":
            return httpx.Response(200, json={"data": []})
        requested.append(request.url.params["fields"])
        ad = {
            "id": "120000000000401",
            "name": "Rejected ad",
            "campaign_id": "120000000000101",
            "status": "ACTIVE",
            "effective_status": "DISAPPROVED",
            "ad_review_feedback": {
                "global": {"policy": "Health claims", "number": 7, "long": long_reason},
                # Reasons for one platform only are nested under its name; other shapes are dropped.
                "placement_specific": {
                    "facebook": {"Alcohol": "Not allowed here", "number": 7},
                    "story": ["x"],
                },
                "ignored": "not a group",
            }
            | {f"group{n}": {f"reason{n}": "text"} for n in range(12)},
        }
        plain = {**ad, "id": "120000000000402", "effective_status": "ACTIVE"}
        del plain["ad_review_feedback"]
        return httpx.Response(200, json={"data": [ad, plain]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        report = await _graph(http).ads_report(
            SecretStr("user-tok"),
            "900000000000001",
            since=date(2026, 11, 6),
            until=date(2026, 12, 4),
            usage_ceiling_pct=75,
        )

    rejected, plain_ad = report.ads
    assert "ad_review_feedback" in requested[0].split(",")
    # At most 10 reasons, each at most 300 characters, in Meta's order.
    assert len(rejected.reasons) == 10
    assert rejected.reasons[0] == "policy: Health claims"
    assert rejected.reasons[1] == f"long: {long_reason}"[:300]
    assert rejected.reasons[2] == "facebook: Alcohol: Not allowed here"
    assert plain_ad.reasons == ()


async def test_figures_and_alerts_of_an_earlier_binding_are_not_shown_again(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)
    fresh = await _sync(client, auth, tenant, set_id, worker)
    window = _week(fresh)
    alerted = await _summary(client, auth, tenant, set_id, window)

    # A -> B (synced) -> A again: A's old rows are still stored, but not of this binding yet.
    await _bind(client, auth, tenant, set_id, CLIENT_ACCOUNT.account_id)
    await worker()
    await _bind(client, auth, tenant, set_id, SANDBOX.account_id)
    again = await _summary(client, auth, tenant, set_id, window)

    assert (alerted["pacing_alert_count"], alerted["campaigns"]) == (1, 2)
    assert again["freshness"]["status"] == "NEVER_SYNCED"
    assert (again["pacing_alert_count"], again["pacing_alerts"], again["campaigns"]) == (0, [], 0)
    assert again["totals"]["spend"] == "0.00"


async def test_a_campaign_meta_no_longer_lists_stops_pacing(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)
    await _sync(client, auth, tenant, set_id, worker)

    meta_graph.campaigns = [LEADS]  # deleted on Meta
    await _sync(client, auth, tenant, set_id, worker)
    page = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns",
        headers=auth("admin-a", tenant),
        params=_yesterday(),
    )
    summary = await _summary(client, auth, tenant, set_id)

    gone = next(c for c in page.json()["items"] if c["meta_campaign_id"] == AWARENESS.campaign_id)
    assert gone["pacing"]["state"] == "NOT_RUNNING"
    # Only what Meta listed at the last sync is counted; no alert is left open.
    assert (summary["campaigns"], summary["pacing_alert_count"]) == (1, 0)
    assert [action for action, _ in await _events(connection, tenant)] == [
        "AD_PACING_ALERT",
        "AD_PACING_CLEARED",
    ]


async def test_the_sync_is_off_unless_switched_on(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    settings: list[Settings],
    meta_graph: FakeAdsGraph,
) -> None:
    settings[0] = settings[0].model_copy(update={"ad_spend_sync_enabled": False})
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    refused = await _ask(client, auth, tenant, set_id)
    data = await _summary(
        client, auth, tenant, set_id, {"from_date": "2026-12-01", "to_date": "2026-12-03"}
    )

    assert refused.status_code == 501
    assert meta_graph.report_calls == []
    fresh = data["freshness"]
    assert isinstance(fresh, dict)
    assert fresh["status"] == "NEVER_SYNCED"
    assert "AD_SPEND_SYNC_ENABLED" in fresh["sync_paused_reason"]
    # Days never synced are not zeros.
    assert [(d["synced"], d["metrics"]) for d in data["daily"]] == [(False, None)] * 3


async def test_an_unreadable_ad_account_is_not_synced(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    headers = auth("admin-a", tenant)
    await client.post(f"{API}/social-sets/{set_id}/ad-account/disconnect", headers=headers)

    refused = await _ask(client, auth, tenant, set_id)
    report = await worker()
    summary = await _summary(client, auth, tenant, set_id)

    assert refused.status_code == 409
    assert refused.json()["code"] == "AD_ACCOUNT_NOT_READABLE"
    assert sum(report.outcomes.values()) == 0
    assert "DISCONNECTED" in summary["freshness"]["sync_paused_reason"]
    assert meta_graph.report_calls == []


async def test_campaigns_and_ads_page_with_a_cursor(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, worker: Worker
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id, worker)
    headers = auth("admin-a", tenant)
    window = {**_yesterday(), "limit": "1"}

    first = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns", headers=headers, params=window
    )
    cursor = first.json()["next_cursor"]
    second = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns",
        headers=headers,
        params={**window, "cursor": cursor},
    )
    ads = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns/{AWARENESS.campaign_id}/ads",
        headers=headers,
        params=window,
    )

    assert [c["meta_campaign_id"] for c in first.json()["items"]] == [AWARENESS.campaign_id]
    assert cursor == AWARENESS.campaign_id
    assert [c["meta_campaign_id"] for c in second.json()["items"]] == [LEADS.campaign_id]
    assert second.json()["next_cursor"] is None
    assert ads.json()["next_cursor"] == AWARENESS_ADS[0].ad_id


@pytest.mark.parametrize(
    "params",
    [
        {"from_date": "2026-12-05", "to_date": "2026-12-01"},
        {"from_date": "2026-01-01", "to_date": "2026-12-01"},
        {"from_date": "2026-12-01"},
        {"from_date": "2026-12-01", "to_date": "2026-12-01", "limit": "101"},
        {"from_date": "2026-12-01", "to_date": "2026-12-01", "cursor": "act_1"},
        {"from_date": "2026-12-01", "to_date": "2026-12-01", "unknown": "1"},
    ],
)
async def test_invalid_windows_and_cursors_are_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, params: dict[str, str]
) -> None:
    set_id = await _bound_set(client, auth, world.a.tenant_id)

    response = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns",
        headers=auth("admin-a", world.a.tenant_id),
        params=params,
    )

    assert response.status_code == 422


async def test_only_admins_of_the_tenant_read_or_sync_spend(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, worker: Worker
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    await _sync(client, auth, world.a.tenant_id, set_a, worker)
    window = _yesterday()
    paths = [
        f"/social-sets/{set_a}/ad-spend",
        f"/social-sets/{set_a}/ad-campaigns",
        f"/social-sets/{set_a}/ad-campaigns/{AWARENESS.campaign_id}/ads",
    ]

    async def answers(headers: dict[str, str]) -> list[int]:
        reads = [await client.get(f"{API}{p}", headers=headers, params=window) for p in paths]
        sync = await client.post(f"{API}/social-sets/{set_a}/ad-spend/sync", headers=headers)
        return [r.status_code for r in [*reads, sync]]

    creator = await answers(auth("creator-a", world.a.tenant_id))
    other_tenant = await answers(auth("admin-b", world.b.tenant_id))
    set_b = await client.post(
        f"{API}/social-sets", headers=auth("admin-b", world.b.tenant_id), json={"name": "B set"}
    )
    no_ad_account = await client.get(
        f"{API}/social-sets/{set_b.json()['id']}/ad-spend",
        headers=auth("admin-b", world.b.tenant_id),
        params=window,
    )
    unknown_campaign = await client.get(
        f"{API}/social-sets/{set_a}/ad-campaigns/999999/ads",
        headers=auth("admin-a", world.a.tenant_id),
        params=window,
    )

    assert creator == [403] * 4
    assert other_tenant == [404] * 4
    assert (no_ad_account.status_code, unknown_campaign.status_code) == (404, 404)


async def test_the_spend_tables_are_tenant_isolated_with_least_privilege(
    connection: AsyncConnection, world: World
) -> None:
    security = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,"
        " (SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname"
        "  AND p.policyname = 'tenant_isolation') AS policies"
        " FROM pg_class c WHERE c.relname = ANY(:tables) AND c.relkind = 'r'",
        {"tables": list(TABLES)},
    )
    grants = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT table_name, grantee, privilege_type FROM information_schema.role_table_grants"
        " WHERE table_name = ANY(:tables) AND grantee IN ('marketing_app', 'marketing_worker')",
        {"tables": [*TABLES, "social_set_ad_accounts"]},
    )
    execute = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT r.rolname FROM pg_roles r WHERE r.rolname IN"
        " ('marketing_app', 'marketing_worker', 'public')"
        " AND has_function_privilege(r.rolname, 'ad_spend_sync_due(integer)', 'EXECUTE')",
    )

    assert {(r.relname, r.relrowsecurity, r.relforcerowsecurity, r.policies) for r in security} == {
        (table, True, True, 1) for table in TABLES
    }
    held = {(g.table_name, g.grantee, g.privilege_type) for g in grants}
    expected = {
        # The API reads the figures and asks for syncs (an upsert of the sync row).
        "marketing_app": {
            "ad_spend_syncs": {"SELECT", "INSERT", "UPDATE"},
            "ad_campaigns": {"SELECT"},
            "ad_campaign_ads": {"SELECT"},
            "ad_daily_metrics": {"SELECT"},
        },
        # The worker syncs: daily figures are replaced (deleted and inserted), never updated.
        "marketing_worker": {
            "ad_spend_syncs": {"SELECT", "INSERT", "UPDATE"},
            "ad_campaigns": {"SELECT", "INSERT", "UPDATE"},
            "ad_campaign_ads": {"SELECT", "INSERT", "UPDATE"},
            "ad_daily_metrics": {"SELECT", "INSERT", "DELETE"},
        },
    }
    for role, tables in expected.items():
        for table, privileges in tables.items():
            assert {p for t, g, p in held if t == table and g == role} == privileges
    assert {p for t, g, p in held if t == "social_set_ad_accounts" and g == "marketing_worker"} == {
        "SELECT"
    }
    assert [r.rolname for r in execute] == ["marketing_worker"]


async def test_another_tenant_never_sees_the_figures(
    connection: AsyncConnection,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    worker: Worker,
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    await _sync(client, auth, world.a.tenant_id, set_a, worker)

    # As the API's role with tenant B bound, none of A's rows is visible.
    async with app_session(connection) as db:
        await db.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.b.tenant_id)}
        )
        counts = [
            (await db.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()  # noqa: S608 (constant)
            for table in TABLES
        ]
        await db.commit()

    assert counts == [0, 0, 0, 0]


# ---- The scheduled sync (worker)


async def test_the_scheduled_sync_reads_due_sets_once_per_interval_as_the_worker(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    set_b = await _bound_set(client, auth, world.b.tenant_id, sub="admin-b")

    first = await worker()
    second = await worker()

    assert first.outcomes[SyncOutcome.SUCCEEDED] == 2
    assert sum(second.outcomes.values()) == 0  # not due until AD_SPEND_SYNC_INTERVAL_SECONDS
    # Each set's first sync: the 90-day backfill in three slices.
    assert len(meta_graph.report_calls) == 2 * 3
    window = _yesterday()
    for tenant, set_id, sub in (
        (world.a.tenant_id, set_a, "admin-a"),
        (world.b.tenant_id, set_b, "admin-b"),
    ):
        summary = await client.get(
            f"{API}/social-sets/{set_id}/ad-spend", headers=auth(sub, tenant), params=window
        )
        assert summary.json()["freshness"]["last_trigger"] == "SCHEDULED"
        assert summary.json()["campaigns"] == 2


async def test_the_scheduled_sync_backs_off_after_throttling_and_skips_unreadable_accounts(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
) -> None:
    tenant = world.a.tenant_id
    throttled_set = await _bound_set(client, auth, tenant)
    disconnected = await _bound_set(client, auth, tenant)
    await client.post(
        f"{API}/social-sets/{disconnected}/ad-account/disconnect", headers=auth("admin-a", tenant)
    )
    meta_graph.report_error = MetaThrottledError("Too many calls", code=80004, regain_seconds=600)

    first = await worker()
    second = await worker()

    assert first.outcomes[SyncOutcome.THROTTLED] == 1
    assert sum(second.outcomes.values()) == 0
    assert [call[0] for call in meta_graph.report_calls] == [SANDBOX.account_id]
    row = await _sync_row(connection, tenant, throttled_set)
    assert (row.last_outcome, row.consecutive_failures, row.lease_until) == ("THROTTLED", 1, None)
    assert row.wait >= timedelta(seconds=590)


async def test_a_crash_inside_a_sync_is_recorded_and_frees_the_set(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    worker: Worker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    good = await _sync(client, auth, tenant, set_id, worker)
    # Not a Meta answer: a bug, a database failure.
    meta_graph.report_error = RuntimeError("synthetic bug")

    asked = await _ask(client, auth, tenant, set_id)
    with caplog.at_level(logging.ERROR, logger="app.workers.ad_spend"):
        report = await worker()
    row = await _sync_row(connection, tenant, set_id)
    again = await _ask(client, auth, tenant, set_id)
    data = await _summary(client, auth, tenant, set_id, _week(good))

    assert asked.status_code == 202
    assert (report.errors, sum(report.outcomes.values())) == (1, 0)
    assert any("ad spend sync crashed" in r.getMessage() for r in caplog.records)
    assert (row.last_outcome, row.last_error_code, row.lease_until) == (
        "FAILED",
        "INTERNAL_ERROR",
        None,
    )
    assert (row.consecutive_failures, row.manual_requested_at) == (1, None)
    assert row.wait > timedelta(0)  # backs off
    assert again.status_code == 202  # not held by a stale lease
    assert data["totals"]["spend"] == "87.50"  # last good figures
    assert data["freshness"]["last_error_code"] == "INTERNAL_ERROR"


async def test_the_scheduled_sync_does_nothing_when_switched_off(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    await _bound_set(client, auth, world.a.tenant_id)
    off = settings[0].model_copy(update={"ad_spend_sync_enabled": False})

    report = await run_once(sessions, meta_graph, CIPHER, off)

    assert sum(report.outcomes.values()) == 0
    assert meta_graph.report_calls == []


async def test_an_unreadable_token_is_recorded_not_raised(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    set_id = await _bound_set(client, auth, world.a.tenant_id)
    # A different, obviously fake key: 32 bytes of "1".
    other_key = "k1:" + base64.urlsafe_b64encode(b"1" * 32).decode()

    report = await run_once(sessions, meta_graph, TokenCipher(SecretStr(other_key)), settings[0])
    summary = await _summary(client, auth, world.a.tenant_id, set_id)

    assert report.outcomes[SyncOutcome.FAILED] == 1
    assert meta_graph.report_calls == []
    assert summary["freshness"]["last_error_code"] == "TOKEN_UNREADABLE"


# ---- Units: pacing, budgets and the account's day


def _day(hours: float) -> LocalDay:
    return LocalDay(date(2026, 12, 4), round(hours * 3600), 86400)


NOW = datetime(2026, 12, 4, 17, tzinfo=UTC)
DAILY_50 = Budget(BudgetType.DAILY, BudgetLevel.CAMPAIGN, Decimal(50), None, None)
FLIGHT = Budget(
    BudgetType.LIFETIME,
    BudgetLevel.CAMPAIGN,
    Decimal(3000),
    datetime(2026, 11, 20, 17, tzinfo=UTC),
    datetime(2026, 12, 20, 17, tzinfo=UTC),
)


@pytest.mark.parametrize(
    ("budget", "today", "lifetime", "hours", "state", "ratio"),
    [
        # Half the day gone: $25 expected. $25 on track, $30 = 1.2 is ahead, $51 over budget.
        (DAILY_50, "25", "0", 12, PacingState.ON_TRACK, "1.0000"),
        (DAILY_50, "29.99", "0", 12, PacingState.ON_TRACK, "1.1996"),
        (DAILY_50, "30", "0", 12, PacingState.AHEAD, "1.2000"),
        (DAILY_50, "51", "0", 23.9, PacingState.OVER_BUDGET, "1.0243"),
        # Ten minutes past midnight the budget is prorated over an hour, not ten minutes.
        (DAILY_50, "2", "0", 1 / 6, PacingState.ON_TRACK, "0.9600"),
        # Lifetime: 14 of 30 days gone, $1,400 expected.
        (FLIGHT, "0", "1400", 0, PacingState.ON_TRACK, "1.0000"),
        (FLIGHT, "0", "1700", 0, PacingState.AHEAD, "1.2143"),
        (FLIGHT, "0", "3000.01", 0, PacingState.OVER_BUDGET, "2.1429"),
    ],
)
def test_pacing_compares_spend_with_the_prorated_budget(
    budget: Budget, today: str, lifetime: str, hours: float, state: PacingState, ratio: str
) -> None:
    pacing = evaluate_pacing(
        effective_status="ACTIVE",
        budget=budget,
        today_spend=Decimal(today),
        lifetime_spend=Decimal(lifetime),
        now=NOW,
        local_day=_day(hours),
        tolerance_pct=20,
    )

    assert (pacing.state, pacing.ratio) == (state, Decimal(ratio))


@pytest.mark.parametrize(
    ("status", "budget", "now", "state"),
    [
        ("PAUSED", DAILY_50, NOW, PacingState.NOT_RUNNING),
        (
            "ACTIVE",
            Budget(BudgetType.NONE, BudgetLevel.NONE, None, None, None),
            NOW,
            PacingState.NO_BUDGET,
        ),
        ("ACTIVE", FLIGHT, datetime(2026, 11, 1, tzinfo=UTC), PacingState.NOT_RUNNING),
        (
            "ACTIVE",
            Budget(BudgetType.LIFETIME, BudgetLevel.AD_SET, Decimal(10), NOW, None),
            NOW,
            PacingState.NO_BUDGET,
        ),
        # From its stop on a campaign is not running, whatever its budget.
        ("ACTIVE", FLIGHT, FLIGHT.stop_time, PacingState.NOT_RUNNING),
        ("ACTIVE", FLIGHT, datetime(2027, 1, 5, tzinfo=UTC), PacingState.NOT_RUNNING),
        (
            "ACTIVE",
            Budget(BudgetType.DAILY, BudgetLevel.CAMPAIGN, Decimal(50), None, NOW),
            NOW + timedelta(hours=1),
            PacingState.NOT_RUNNING,
        ),
    ],
)
def test_pacing_needs_a_running_campaign_and_a_budget(
    status: str, budget: Budget, now: datetime, state: PacingState
) -> None:
    pacing = evaluate_pacing(
        effective_status=status,
        budget=budget,
        today_spend=Decimal(100),
        lifetime_spend=Decimal(100),
        now=now,
        local_day=_day(12),
        tolerance_pct=20,
    )

    assert (pacing.state, pacing.ratio, pacing.expected) == (state, None, None)


def test_budgets_come_from_the_campaign_or_its_active_ad_sets() -> None:
    def ad_set(daily: int | None, lifetime: int | None, status: str = "ACTIVE") -> MetaAdSet:
        return MetaAdSet(
            adset_id=uuid4().hex,
            campaign_id=LEADS.campaign_id,
            effective_status=status,
            daily_budget=daily,
            lifetime_budget=lifetime,
            start_time=LEADS.start_time,
            end_time=LEADS.stop_time,
        )

    daily_sets = [ad_set(2000, None), ad_set(3000, None), ad_set(9900, None, "PAUSED")]
    mixed = [ad_set(2000, None), ad_set(None, 5000)]
    awareness = campaign_budget(AWARENESS, [], "USD")
    by_ad_sets = campaign_budget(LEADS, daily_sets, "USD")
    lifetime = campaign_budget(LEADS, [LEADS_AD_SET], "USD")

    assert (awareness.type, awareness.level, awareness.amount) == (
        BudgetType.DAILY,
        BudgetLevel.CAMPAIGN,
        Decimal(50),
    )
    assert (by_ad_sets.type, by_ad_sets.level, by_ad_sets.amount) == (
        BudgetType.DAILY,
        BudgetLevel.AD_SET,
        Decimal(50),
    )
    assert (lifetime.type, lifetime.amount, lifetime.stop_time) == (
        BudgetType.LIFETIME,
        Decimal(1500),
        LEADS.stop_time,
    )
    assert campaign_budget(LEADS, mixed, "USD").type is BudgetType.NONE
    # Meta's currencies with offset 1 have no minor unit.
    assert (to_major(5000, "JPY"), to_major(5000, "USD")) == (Decimal(5000), Decimal(50))


def _ad_set(
    daily: int | None,
    lifetime: int | None,
    status: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> MetaAdSet:
    return MetaAdSet(
        adset_id=uuid4().hex,
        campaign_id=LEADS.campaign_id,
        effective_status=status,
        daily_budget=daily,
        lifetime_budget=lifetime,
        start_time=start,
        end_time=end,
    )


def _pace(budget: Budget, *, today: str = "0", lifetime: str = "0", now: datetime = NOW) -> Pacing:
    return evaluate_pacing(
        effective_status="ACTIVE",
        budget=budget,
        today_spend=Decimal(today),
        lifetime_spend=Decimal(lifetime),
        now=now,
        local_day=_day(18),
        tolerance_pct=20,
    )


def test_a_finished_ad_set_still_counts_towards_a_lifetime_budget() -> None:
    # A: $500 lifetime, finished after spending $500. B: $500 lifetime, running, $100 spent.
    # Spend since the start ($600) includes A, so A's budget counts too: $1,000 over the flight.
    flight = (datetime(2026, 11, 20, 17, tzinfo=UTC), datetime(2026, 12, 20, 17, tzinfo=UTC))
    finished = _ad_set(None, 50_000, "CAMPAIGN_PAUSED", start=flight[0], end=NOW)
    running = _ad_set(None, 50_000, "ACTIVE", start=flight[0], end=flight[1])
    deleted = _ad_set(None, 90_000, "DELETED", start=flight[0], end=flight[1])

    budget = campaign_budget(LEADS, [finished, running, deleted], "USD")
    _, lifetime = budget_spend(
        budget,
        campaign_today=Decimal(0),
        campaign_lifetime=Decimal(600),
        adset_today={},
        adset_lifetime={finished.adset_id: Decimal(500), running.adset_id: Decimal(100)},
    )
    pacing = _pace(budget, lifetime=str(lifetime))

    assert (budget.type, budget.level, budget.amount) == (
        BudgetType.LIFETIME,
        BudgetLevel.AD_SET,
        Decimal(1000),
    )
    assert (budget.start_time, budget.stop_time) == flight
    # 14 of 30 days gone: $466.67 expected, $600 spent, 1.29: ahead, but not over budget.
    assert (pacing.state, pacing.ratio) == (PacingState.AHEAD, Decimal("1.2857"))


def test_an_ad_set_paused_after_spending_today_counts_towards_a_daily_budget() -> None:
    # A: $50 a day, paused this afternoon after spending $40. B: $50 a day, running, $20 spent.
    paused = _ad_set(5000, None, "PAUSED")
    running = _ad_set(5000, None, "ACTIVE")

    counted = campaign_budget(LEADS, [paused, running], "USD", frozenset({paused.adset_id}))
    active_only = campaign_budget(LEADS, [paused, running], "USD")
    today, _ = budget_spend(
        counted,
        campaign_today=Decimal(60),
        campaign_lifetime=Decimal(60),
        adset_today={paused.adset_id: Decimal(40), running.adset_id: Decimal(20)},
        adset_lifetime={},
    )

    assert (counted.amount, today) == (Decimal(100), Decimal(60))
    # 18 of 24 hours gone: $75 expected, $60 spent.
    assert (_pace(counted, today="60").state, _pace(counted, today="60").ratio) == (
        PacingState.ON_TRACK,
        Decimal("0.8000"),
    )
    # Without A's budget, A's spend would look like an overspend.
    assert active_only.amount == Decimal(50)
    assert _pace(active_only, today="60").state is PacingState.OVER_BUDGET


def test_spend_of_a_deleted_ad_set_never_counts_against_the_others_budgets() -> None:
    # A: $500 lifetime, spent $400, then deleted (Meta's ad set listing leaves it out). B: $500
    # lifetime, running, $50 spent, halfway through its flight. The campaign spent $450.
    flight = (NOW - timedelta(days=15), NOW + timedelta(days=15))
    b = _ad_set(None, 50_000, "ACTIVE", start=flight[0], end=flight[1])

    budget = campaign_budget(LEADS, [b], "USD")
    today, lifetime = budget_spend(
        budget,
        campaign_today=Decimal(0),
        campaign_lifetime=Decimal(450),
        adset_today={},
        adset_lifetime={"120000000000999": Decimal(400), b.adset_id: Decimal(50)},
    )
    pacing = _pace(budget, today=str(today), lifetime=str(lifetime))

    # B's $50 against B's $250 so far, not the campaign's $450 (which would read 1.8, AHEAD).
    assert (budget.amount, budget.adset_ids, lifetime) == (
        Decimal(500),
        frozenset({b.adset_id}),
        Decimal(50),
    )
    assert (pacing.state, pacing.ratio) == (PacingState.ON_TRACK, Decimal("0.2000"))
    # A campaign budget compares with the campaign's spend.
    awareness = campaign_budget(AWARENESS, [b], "USD")
    assert budget_spend(
        awareness,
        campaign_today=Decimal(7),
        campaign_lifetime=Decimal(450),
        adset_today={b.adset_id: Decimal(1)},
        adset_lifetime={b.adset_id: Decimal(50)},
    ) == (Decimal(7), Decimal(450))


def test_coverage_restarts_after_a_gap_longer_than_the_backfill() -> None:
    first, last = date(2026, 6, 1), date(2026, 6, 30)

    assert coverage(None, None, (date(2026, 9, 1), date(2026, 9, 30))) == (
        date(2026, 9, 1),
        date(2026, 9, 30),
    )
    # Continuing (the day after the last one) or overlapping: the coverage grows.
    assert coverage(first, last, (date(2026, 7, 1), date(2026, 7, 5))) == (first, date(2026, 7, 5))
    assert coverage(first, last, (date(2026, 6, 20), date(2026, 7, 5))) == (
        first,
        date(2026, 7, 5),
    )
    # A gap: the days in between were never read, so they are not covered.
    assert coverage(first, last, (date(2026, 7, 3), date(2026, 7, 5))) == (
        date(2026, 7, 3),
        date(2026, 7, 5),
    )


async def test_the_account_day_follows_its_time_zone_and_dst(connection: AsyncConnection) -> None:
    async with app_session(connection) as db:
        kolkata = await local_day(db, datetime(2026, 12, 4, 20, tzinfo=UTC), "Asia/Kolkata")
        new_york_dst = await local_day(
            db, datetime(2026, 11, 1, 16, tzinfo=UTC), "America/New_York"
        )
        await db.commit()

    # 20:00 UTC is 01:30 the next day in Kolkata.
    assert (kolkata.day, kolkata.elapsed_seconds, kolkata.length_seconds) == (
        date(2026, 12, 5),
        5400,
        86400,
    )
    # 1 Nov 2026 in New York has 25 hours; 16:00 UTC is 11:00 EST, 12 hours after midnight EDT.
    assert (new_york_dst.day, new_york_dst.elapsed_seconds, new_york_dst.length_seconds) == (
        date(2026, 11, 1),
        12 * 3600,
        25 * 3600,
    )


# ---- Units: the Marketing API client


def test_usage_headers_give_the_peak_and_metas_regain_estimate() -> None:
    headers = {
        "x-business-use-case-usage": json.dumps(
            {
                "800000000000001": [
                    {
                        "type": "ads_insights",
                        "call_count": 41,
                        "total_cputime": 12,
                        "total_time": 80,
                        "estimated_time_to_regain_access": 5,
                    }
                ]
            }
        ),
        "x-ad-account-usage": json.dumps({"acc_id_util_pct": 9.5, "reset_time_duration": 120}),
        "x-fb-ads-insights-throttle": json.dumps({"app_id_util_pct": 3, "acc_id_util_pct": 7}),
    }

    usage = read_usage(headers)

    assert (usage.peak_pct, usage.regain_seconds) == (80, 300)
    assert read_usage({}) == read_usage({"x-ad-account-usage": "not json"})
    assert read_usage({"x-ad-account-usage": '{"acc_id_util_pct": NaN}'}).peak_pct == 0


def _graph(http: httpx.AsyncClient) -> HttpMetaGraph:
    return HttpMetaGraph(
        http,
        graph_base_url="https://graph.facebook.com",
        version="v26.0",
        app_id="123",
        app_secret=SecretStr("app-secret"),
    )


# Every query parameter the spend sync may send. Nothing about a person, lead or study page.
ALLOWED_PARAMS = {
    "fields",
    "limit",
    "after",
    "level",
    "time_increment",
    "time_range",
    "date_preset",
    "appsecret_proof",
}


async def test_the_spend_report_is_read_only_paged_and_aggregate() -> None:
    seen: list[httpx.Request] = []
    campaign = {
        "id": "120000000000101",
        "name": "Awareness",
        "objective": "OUTCOME_AWARENESS",
        "status": "ACTIVE",
        "effective_status": "ACTIVE",
        "daily_budget": "5000",
        "start_time": "2026-11-01T00:00:00-0400",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path.removeprefix("/v26.0/act_900000000000001/")
        params = request.url.params
        if path == "campaigns" and "after" not in params:
            # Two pages: the cursor is followed.
            return httpx.Response(
                200,
                json={
                    "data": [campaign],
                    "paging": {"cursors": {"after": "c1"}, "next": "https://graph.facebook.com/n"},
                },
            )
        answers: dict[str, object] = {
            "campaigns": {"data": [{**campaign, "id": "120000000000102", "daily_budget": "0"}]},
            "adsets": {
                "data": [
                    {
                        "id": "120000000000202",
                        "campaign_id": "120000000000101",
                        "effective_status": "ACTIVE",
                        "daily_budget": "2500",
                        "start_time": "1764547200",
                        "end_time": "0",
                    }
                ]
            },
            "ads": {
                "data": [
                    {
                        "id": "120000000000301",
                        "name": "Ad A",
                        "campaign_id": "120000000000101",
                        "adset_id": "120000000000202",
                        "status": "ACTIVE",
                        "effective_status": "ACTIVE",
                    }
                ]
            },
        }
        if path == "insights" and params.get("date_preset") == "maximum":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "campaign_id": "120000000000101",
                            "spend": "400.25",
                            "date_start": "2026-11-01",
                        }
                    ]
                },
            )
        if path == "insights":
            row = {
                "campaign_id": "120000000000101",
                "date_start": "2026-12-03",
                "date_stop": "2026-12-03",
                "spend": "12.34",
                "impressions": "1000",
                "clicks": "40",
                "results": [
                    {
                        "indicator": "actions:onsite_conversion.lead_grouped",
                        "values": [{"value": "3", "attribution_windows": ["default"]}],
                    }
                ],
            }
            if params["level"] == "ad":
                row["ad_id"] = "120000000000301"
            return httpx.Response(200, json={"data": [row]})
        return httpx.Response(200, json=answers[path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        report = await _graph(http).ads_report(
            SecretStr("user-tok"),
            "900000000000001",
            since=date(2026, 11, 6),
            until=date(2026, 12, 4),
            usage_ceiling_pct=75,
        )

    assert [c.campaign_id for c in report.campaigns] == ["120000000000101", "120000000000102"]
    first = report.campaigns[0]
    assert (first.daily_budget, first.start_time) == (5000, datetime(2026, 11, 1, 4, tzinfo=UTC))
    assert report.campaigns[1].daily_budget is None  # "0" is no budget
    (ad_set,) = report.ad_sets
    # A UNIX start and an end of 0 (no end), as the ad set reference allows.
    assert (ad_set.daily_budget, ad_set.start_time, ad_set.end_time) == (
        2500,
        datetime(2025, 12, 1, tzinfo=UTC),
        None,
    )
    (day,) = report.campaign_days
    assert (day.day, day.spend, day.impressions, day.clicks, day.results) == (
        date(2026, 12, 3),
        Decimal("12.34"),
        1000,
        40,
        3,
    )
    (ad_day,) = report.ad_days
    assert (ad_day.object_id, ad_day.campaign_id) == ("120000000000301", "120000000000101")
    assert report.lifetime_spend == {"120000000000101": Decimal("400.25")}
    assert {request.method for request in seen} == {"GET"}  # nothing is created or spent
    daily = next(
        r for r in seen if r.url.params.get("level") == "campaign" and "time_range" in r.url.params
    )
    assert daily.url.params["time_increment"] == "1"
    assert json.loads(daily.url.params["time_range"]) == {
        "since": "2026-11-06",
        "until": "2026-12-04",
    }
    assert "results" in daily.url.params["fields"]
    for request in seen:
        assert set(request.url.params) <= ALLOWED_PARAMS
        assert "user-tok" not in str(request.url)
        assert request.headers["authorization"] == "Bearer user-tok"


async def test_meta_throttling_and_high_usage_stop_the_report() -> None:
    def throttled(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={
                "x-ad-account-usage": json.dumps(
                    {"acc_id_util_pct": 100, "reset_time_duration": 300}
                )
            },
            json={
                "error": {
                    "message": "User request limit reached",
                    "code": 17,
                    "error_subcode": 2446079,
                }
            },
        )

    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "x-fb-ads-insights-throttle": json.dumps(
                    {"app_id_util_pct": 90, "acc_id_util_pct": 10}
                )
            },
            json={"data": []},
        )

    # Meta's error with its reset estimate (300 s); our own ceiling, with none.
    for handler, code, regain in ((throttled, 17, 300), (busy, None, None)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(MetaThrottledError, match="limit") as stopped:
                await _graph(http).ads_report(
                    SecretStr("user-tok"),
                    "1",
                    since=date(2026, 12, 1),
                    until=date(2026, 12, 4),
                    usage_ceiling_pct=75,
                )
        assert (stopped.value.code, stopped.value.regain_seconds) == (code, regain)


async def test_a_report_with_too_many_pages_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(meta_graph_module, "REPORT_MAX_PAGES", 2)

    def endless(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"data": [], "paging": {"cursors": {"after": "x"}, "next": "https://n"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(endless)) as http:
        with pytest.raises(MetaReportTooLargeError, match="More than 2 pages"):
            await _graph(http).ads_report(
                SecretStr("user-tok"),
                "1",
                since=date(2026, 12, 1),
                until=date(2026, 12, 4),
                usage_ceiling_pct=75,
            )


def test_no_meta_pixel_or_conversions_api_in_the_service() -> None:
    # Nothing about patients or leads is sent to Meta: no Pixel snippet and no Conversions API
    # events endpoint anywhere in the app. NRC-52's audit route /ad-runs/{ad_run_id}/events reads
    # our own table, not Meta, so it is not counted.
    sources = Path(__file__).resolve().parents[1] / "app"
    pattern = re.compile(
        r"fbq\(|fbevents|connect\.facebook\.net|(?<!\{ad_run_id\})/events\b|conversions_api", re.I
    )
    offenders = [
        str(path)
        for path in sources.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    ]

    assert offenders == []
