# Ad spend and results per campaign and ad, with freshness and pacing (NRC-54). Meta is faked
# (tests/meta_world.py) with a synthetic sandbox ad account; nothing here calls the real
# Marketing API, and every figure is synthetic.

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.config import Settings, get_settings
from app.core.crypto import TokenCipher
from app.models import Membership
from app.models.ad_spend import BudgetLevel, BudgetType, PacingState, SyncOutcome
from app.services import meta_graph as meta_graph_module
from app.services.ad_spend import (
    Budget,
    LocalDay,
    campaign_budget,
    evaluate_pacing,
    local_day,
    to_major,
)
from app.services.channel_accounts import MetaConfig, require_config
from app.services.meta_graph import (
    HttpMetaGraph,
    MetaAdSet,
    MetaGraphError,
    MetaReportTooLargeError,
    MetaThrottledError,
    read_usage,
)
from app.workers.ad_spend import run_once
from tests.conftest import AuthHeaders, Sessions, World, _session, app_session, owner_sql
from tests.meta_world import (
    AWARENESS,
    AWARENESS_ADS,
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


async def _bound_set(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> str:
    headers = auth(sub, tenant)
    created = await client.post(
        f"{API}/social-sets", headers=headers, json={"name": f"Set {uuid4().hex[:6]}"}
    )
    assert created.status_code == 201, created.text
    set_id: str = created.json()["id"]
    started = await client.post(f"{API}/integrations/meta/ads/connect", headers=headers, json={})
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    await _callback(client, state=state, code="good-code")
    bound = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=headers,
        json={
            "connection_id": started.json()["connection_id"],
            "ad_account_id": SANDBOX.account_id,
        },
    )
    assert bound.status_code == 200, bound.text
    return set_id


async def _sync(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, set_id: str
) -> httpx.Response:
    return await client.post(
        f"{API}/social-sets/{set_id}/ad-spend/sync", headers=auth("admin-a", tenant)
    )


def _week(sync_body: dict[str, object]) -> dict[str, str]:
    # The last 7 days the sync covered, in the ad account's time zone.
    freshness = sync_body["freshness"]
    assert isinstance(freshness, dict)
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


# ---- Sync and reads through the API


async def test_a_sync_shows_spend_results_status_and_freshness_per_campaign_and_ad(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    synced = await _sync(client, auth, tenant, set_id)

    assert synced.status_code == 200, synced.text
    body = synced.json()
    assert (body["outcome"], body["campaigns"], body["ads"], body["days"]) == (
        "SUCCEEDED",
        2,
        2,
        90,  # first sync: AD_SPEND_SYNC_BACKFILL_DAYS
    )
    assert body["freshness"]["status"] == "FRESH"
    assert body["freshness"]["last_trigger"] == "MANUAL"
    ((account_id, since, until),) = meta_graph.report_calls
    assert (account_id, (until - since).days) == (SANDBOX.account_id, 89)

    week = _week(body)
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
    assert fresh["last_synced_at"] is not None
    assert fresh["last_error_code"] is None
    assert fresh["sync_paused_reason"] is None
    assert data["campaigns"] == 2
    assert [p["figure"] for p in data["pending"]] == [
        "cost_per_enrolled",
        "screened_per_campaign",
        "enrolled_per_campaign",
    ]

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
    assert awareness["pacing"]["state"] in ("ON_TRACK", "AHEAD")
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
    for response in (synced, summary, campaigns, ads):
        assert USER_TOKEN not in response.text


async def test_syncing_again_overwrites_the_days_it_reads_and_never_double_counts(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    first = (await _sync(client, auth, tenant, set_id)).json()
    rows_before = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_daily_metrics")

    # Meta revises the figures (attribution settles); the same sync runs again.
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("20.00"), 1500, 50, 4)
    second = await _sync(client, auth, tenant, set_id)

    assert second.status_code == 200, second.text
    assert second.json()["days"] == 28  # AD_SPEND_SYNC_LOOKBACK_DAYS
    rows_after = await owner_sql(connection, tenant, "SELECT count(*) AS n FROM ad_daily_metrics")
    assert rows_after[0].n == rows_before[0].n  # replaced, not added
    week = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", tenant),
        params=_week(first),
    )
    assert week.json()["totals"]["spend"] == "140.00"  # 7 x 20.00, not 7 x 32.50
    # Days older than the lookback were not read again and keep their figures.
    synced_to = date.fromisoformat(first["freshness"]["synced_to_date"])
    old = synced_to - timedelta(days=40)
    older = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", tenant),
        params={"from_date": str(old), "to_date": str(old)},
    )
    assert older.json()["totals"]["spend"] == "12.50"
    assert older.json()["freshness"]["complete"] is True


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
    error: MetaGraphError,
    code: str,
    outcome: str,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    good = (await _sync(client, auth, tenant, set_id)).json()
    meta_graph.report_error = error

    failed = await _sync(client, auth, tenant, set_id)
    summary = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend", headers=auth("admin-a", tenant), params=_week(good)
    )

    assert failed.status_code == 503
    assert failed.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert failed.json()["details"]["error_code"] == code
    retry_at = datetime.fromisoformat(failed.json()["details"]["retry_after_at"])
    assert retry_at > datetime.now(UTC)
    data = summary.json()
    assert data["totals"]["spend"] == "87.50"  # untouched
    fresh = data["freshness"]
    assert (fresh["last_outcome"], fresh["last_error_code"]) == (outcome, code)
    assert fresh["last_synced_at"] == good["freshness"]["last_synced_at"]
    assert fresh["last_attempt_at"] != fresh["last_synced_at"]
    assert USER_TOKEN not in failed.text
    if outcome == "THROTTLED":
        # Meta's estimate (30 minutes) is waited out, and a manual sync is refused until then.
        assert retry_at >= datetime.now(UTC) + timedelta(seconds=1700)
        again = await _sync(client, auth, tenant, set_id)
        assert again.status_code == 429
        assert again.json()["code"] == "AD_SPEND_SYNC_TOO_SOON"
        assert again.json()["retryable"] is True


async def test_a_manual_sync_moments_after_another_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, settings: list[Settings]
) -> None:
    settings[0] = settings[0].model_copy(update={"ad_spend_manual_min_interval_seconds": 300})
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)

    first = await _sync(client, auth, tenant, set_id)
    second = await _sync(client, auth, tenant, set_id)

    assert (first.status_code, second.status_code) == (200, 429)
    retry_at = datetime.fromisoformat(second.json()["details"]["retry_after_at"])
    assert timedelta(seconds=290) < retry_at - datetime.now(UTC) <= timedelta(seconds=300)


async def test_a_running_sync_holds_the_set(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id)
    await owner_sql(
        connection,
        tenant,
        "UPDATE ad_spend_syncs SET lease_until = now() + interval '5 minutes'",
    )

    held = await _sync(client, auth, tenant, set_id)

    assert held.status_code == 409
    assert held.json()["code"] == "AD_SPEND_SYNC_RUNNING"


async def test_spend_running_ahead_of_budget_raises_a_pacing_alert_and_clears_it(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    # $80 today against a $50 daily budget: over budget at any time of day.
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)

    with caplog.at_level(logging.WARNING, logger="app.services.ad_spend"):
        alerted = await _sync(client, auth, tenant, set_id)
    summary = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", tenant),
        params=_week(alerted.json()),
    )

    assert alerted.json()["pacing_alerts"] == 1
    (alert,) = summary.json()["pacing_alerts"]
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
    await _sync(client, auth, tenant, set_id)
    await _sync(client, auth, tenant, set_id)

    events = await _events(connection, tenant)
    assert [action for action, _ in events] == ["AD_PACING_ALERT", "AD_PACING_CLEARED"]
    details = events[0][1]
    assert (details["meta_campaign_id"], details["to_state"], details["currency"]) == (
        AWARENESS.campaign_id,
        "OVER_BUDGET",
        "USD",
    )


async def test_a_campaign_meta_no_longer_lists_stops_pacing(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    meta_graph.campaign_days[AWARENESS.campaign_id] = DayFigures(Decimal("80.00"), 9000, 300, 5)
    await _sync(client, auth, tenant, set_id)

    meta_graph.campaigns = [LEADS]  # deleted on Meta
    await _sync(client, auth, tenant, set_id)
    page = await client.get(
        f"{API}/social-sets/{set_id}/ad-campaigns",
        headers=auth("admin-a", tenant),
        params={"from_date": "2026-12-01", "to_date": "2026-12-01"},
    )

    gone = next(c for c in page.json()["items"] if c["meta_campaign_id"] == AWARENESS.campaign_id)
    assert gone["pacing"]["state"] == "NOT_RUNNING"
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

    refused = await _sync(client, auth, tenant, set_id)
    summary = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", tenant),
        params={"from_date": "2026-12-01", "to_date": "2026-12-03"},
    )

    assert refused.status_code == 501
    assert meta_graph.report_calls == []
    data = summary.json()
    assert data["freshness"]["status"] == "NEVER_SYNCED"
    assert "AD_SPEND_SYNC_ENABLED" in data["freshness"]["sync_paused_reason"]
    # Days never synced are not zeros.
    assert [(d["synced"], d["metrics"]) for d in data["daily"]] == [(False, None)] * 3


async def test_an_unreadable_ad_account_is_not_synced(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    headers = auth("admin-a", tenant)
    await client.post(f"{API}/social-sets/{set_id}/ad-account/disconnect", headers=headers)

    refused = await _sync(client, auth, tenant, set_id)
    summary = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=headers,
        params={"from_date": "2026-12-01", "to_date": "2026-12-01"},
    )

    assert refused.status_code == 409
    assert refused.json()["code"] == "AD_ACCOUNT_NOT_READABLE"
    assert "DISCONNECTED" in summary.json()["freshness"]["sync_paused_reason"]
    assert meta_graph.report_calls == []


async def test_campaigns_and_ads_page_with_a_cursor(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    tenant = world.a.tenant_id
    set_id = await _bound_set(client, auth, tenant)
    await _sync(client, auth, tenant, set_id)
    headers = auth("admin-a", tenant)
    window = {"from_date": "2026-12-01", "to_date": "2026-12-01", "limit": "1"}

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
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    await _sync(client, auth, world.a.tenant_id, set_a)
    window = {"from_date": "2026-12-01", "to_date": "2026-12-01"}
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
    write = {"SELECT", "INSERT", "UPDATE"}
    for role in ("marketing_app", "marketing_worker"):
        for table in TABLES:
            expected = write | {"DELETE"} if table == "ad_daily_metrics" else write
            assert {p for t, g, p in held if t == table and g == role} == expected
    assert {p for t, g, p in held if t == "social_set_ad_accounts" and g == "marketing_worker"} == {
        "SELECT"
    }
    assert [r.rolname for r in execute] == ["marketing_worker"]


async def test_another_tenant_never_sees_the_figures(
    connection: AsyncConnection, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    await _sync(client, auth, world.a.tenant_id, set_a)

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
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    set_a = await _bound_set(client, auth, world.a.tenant_id)
    set_b = await _bound_set(client, auth, world.b.tenant_id, sub="admin-b")
    cipher = TokenCipher(SecretStr(KEY))

    first = await run_once(sessions, meta_graph, cipher, settings[0])
    second = await run_once(sessions, meta_graph, cipher, settings[0])

    assert first.outcomes[SyncOutcome.SUCCEEDED] == 2
    assert sum(second.outcomes.values()) == 0  # not due until AD_SPEND_SYNC_INTERVAL_SECONDS
    assert len(meta_graph.report_calls) == 2
    window = {"from_date": "2026-12-01", "to_date": "2026-12-01"}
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
    sessions: Sessions,
    meta_graph: FakeAdsGraph,
    settings: list[Settings],
) -> None:
    tenant = world.a.tenant_id
    throttled_set = await _bound_set(client, auth, tenant)
    disconnected = await _bound_set(client, auth, tenant)
    await client.post(
        f"{API}/social-sets/{disconnected}/ad-account/disconnect", headers=auth("admin-a", tenant)
    )
    meta_graph.report_error = MetaThrottledError("Too many calls", code=80004, regain_seconds=600)
    cipher = TokenCipher(SecretStr(KEY))

    first = await run_once(sessions, meta_graph, cipher, settings[0])
    second = await run_once(sessions, meta_graph, cipher, settings[0])

    assert first.outcomes[SyncOutcome.THROTTLED] == 1
    assert sum(second.outcomes.values()) == 0
    assert [call[0] for call in meta_graph.report_calls] == [SANDBOX.account_id]
    (row,) = await owner_sql(
        connection,
        tenant,
        "SELECT social_set_id, last_outcome, consecutive_failures, next_attempt_at - now() AS wait"
        " FROM ad_spend_syncs",
    )
    assert (str(row.social_set_id), row.last_outcome, row.consecutive_failures) == (
        throttled_set,
        "THROTTLED",
        1,
    )
    assert row.wait >= timedelta(seconds=590)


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

    report = await run_once(sessions, meta_graph, TokenCipher(SecretStr(KEY)), off)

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
    other_key = "k1:" + "MTExMTExMTExMTExMTExMTExMTExMTExMTExMTExMTE="

    report = await run_once(sessions, meta_graph, TokenCipher(SecretStr(other_key)), settings[0])
    summary = await client.get(
        f"{API}/social-sets/{set_id}/ad-spend",
        headers=auth("admin-a", world.a.tenant_id),
        params={"from_date": "2026-12-01", "to_date": "2026-12-01"},
    )

    assert report.outcomes[SyncOutcome.FAILED] == 1
    assert meta_graph.report_calls == []
    assert summary.json()["freshness"]["last_error_code"] == "TOKEN_UNREADABLE"


# ---- Units: pacing, budgets and the account's day


def _day(hours: float) -> LocalDay:
    return LocalDay(date(2026, 12, 4), hours * 3600, 86400)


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

    for handler, code in ((throttled, 17), (busy, None)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(MetaThrottledError, match="limit") as stopped:
                await _graph(http).ads_report(
                    SecretStr("user-tok"),
                    "1",
                    since=date(2026, 12, 1),
                    until=date(2026, 12, 4),
                    usage_ceiling_pct=75,
                )
        assert stopped.value.code == code
    assert stopped.value.regain_seconds is None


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
    # events endpoint anywhere in the app.
    sources = Path(__file__).resolve().parents[1] / "app"
    pattern = re.compile(r"fbq\(|fbevents|connect\.facebook\.net|/events\b|conversions_api", re.I)
    offenders = [
        str(path)
        for path in sources.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    ]

    assert offenders == []
