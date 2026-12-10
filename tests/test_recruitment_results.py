# Recruitment results per campaign code and day (NRC-54, NRC-63): importing NRC's totals (CSV and
# JSON), the audit of every run, and the figures they feed: per ad run, per campaign and ad of
# the ad spend pages, and per study and site. Ads run on the fake Marketing API (tests/ad_world).

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes.ad_runs import get_ads_runtime
from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.models import AdCampaign, AdCampaignAd, AdDailyMetric, AdSpendSync
from app.models.ad_spend import BudgetLevel, BudgetType, MetricLevel, PacingState
from app.services import ad_runs
from app.services.ad_audience import PresetAudiencePolicy
from tests.ad_world import AD_ACCOUNT, SITE, Ads, Clock, FakeMetaAds, build_ads
from tests.conftest import (
    APP_ROLE,
    ROOT,
    AuthHeaders,
    IntegrationEnv,
    Sessions,
    World,
    as_role,
    bind_test_tenant,
    owner_session,
    owner_sql,
)
from tests.publication_world import CIPHER, FakeGuard, FakeMedia
from tests.social_world import API

RESULTS = f"{API}/recruitment-results"
IMPORT = f"{RESULTS}/import"
IMPORT_CSV = f"{RESULTS}/import/csv"
APPLY_PAGE = "https://apply.example.org/studies/synthetic-0417"
HEADER = "campaign_code,date,leads,screened,enrolled"
SOURCE = "eClinPro export"
# The revision under this change: downgrading to it removes the three tables.
DOWN_REVISION = "b7e3c91d4a52"
TABLES = ("recruitment_result_imports", "recruitment_results", "recruitment_result_revisions")


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def fake_ads() -> FakeMetaAds:
    return FakeMetaAds()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ads_settings() -> Settings:
    return get_settings().model_copy(
        update={
            "ads_mode": "live",
            "ads_site_presets": {"doral": SITE},
            "ads_apply_hosts": ("apply.example.org",),
        }
    )


@pytest.fixture
def app_overrides(
    guard: FakeGuard, fake_ads: FakeMetaAds, clock: Clock, ads_settings: Settings
) -> dict[Callable[..., object], Callable[..., object]]:
    runtime = ad_runs.AdsRuntime(
        api=fake_ads,
        cipher=CIPHER,
        settings=ads_settings,
        audience=PresetAudiencePolicy({"doral": SITE}),
        guard=guard,
        clock=clock,
        media=FakeMedia(),
    )
    return {
        get_approval_guard: lambda: guard,
        get_ads_runtime: lambda: runtime,
        get_settings: lambda: ads_settings,
    }


@pytest.fixture
async def ads(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    guard: FakeGuard,
    fake_ads: FakeMetaAds,
    clock: Clock,
) -> Ads:
    built = await build_ads(client, auth, connection, world, sessions, guard, fake_ads, clock)
    await built.settings(apply_url=APPLY_PAGE)
    return built


async def _run(ads: Ads, code: str) -> dict[str, Any]:
    response = await ads.create(await ads.published(), campaign_code=code)
    assert response.status_code == 201, response.text
    run: dict[str, Any] = response.json()
    return run


def _csv(*rows: str) -> str:
    return "\n".join((HEADER, *rows)) + "\n"


async def _post_csv(
    ads: Ads,
    body: str,
    *,
    dry_run: bool = False,
    sub: str = "publisher-a",
    content_type: str = "text/csv",
) -> httpx.Response:
    return await ads.client.post(
        IMPORT_CSV,
        headers=ads.headers(sub, **{"Content-Type": content_type}),
        params={"source": SOURCE, "dry_run": str(dry_run).lower()},
        content=body.encode(),
    )


async def _post_json(
    ads: Ads, rows: list[dict[str, Any]], *, dry_run: bool = False, sub: str = "publisher-a"
) -> httpx.Response:
    return await ads.client.post(
        IMPORT,
        headers=ads.headers(sub),
        json={"source": "Apply form", "dry_run": dry_run, "rows": rows},
    )


async def _stored(ads: Ads, sub: str = "publisher-a", **params: str) -> list[dict[str, Any]]:
    response = await ads.client.get(
        RESULTS,
        headers=ads.headers(sub),
        params={"from_date": "2026-12-01", "to_date": "2026-12-31", **params},
    )
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _imports(ads: Ads, sub: str = "publisher-a") -> list[dict[str, Any]]:
    response = await ads.client.get(f"{RESULTS}/imports", headers=ads.headers(sub))
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _revisions(connection: AsyncConnection, ads: Ads) -> list[Any]:
    return await owner_sql(
        connection,
        ads.tenant,
        "SELECT campaign_code, result_date, version, leads, screened, enrolled, previous_leads,"
        " previous_screened, previous_enrolled, recorded_by, import_id"
        " FROM recruitment_result_revisions ORDER BY result_date, version",
    )


async def _ad_spend(
    connection: AsyncConnection, ads: Ads, run: dict[str, Any], days: dict[date, Decimal]
) -> None:
    # Meta's synced figures for the run's campaign and ad, as NRC-54's sync stores them.
    ad_id, campaign_id = run["meta"]["ad_id"], run["meta"]["campaign_id"]
    synced = datetime(2026, 12, 9, 9, tzinfo=UTC)
    async with owner_session(connection, ads.tenant) as db:
        for day, spend in days.items():
            for level, object_id in ((MetricLevel.AD, ad_id), (MetricLevel.CAMPAIGN, campaign_id)):
                db.add(
                    AdDailyMetric(
                        tenant_id=ads.tenant,
                        social_set_id=UUID(ads.set_id),
                        ad_account_id=AD_ACCOUNT,
                        level=level,
                        meta_object_id=object_id,
                        meta_campaign_id=campaign_id,
                        metric_date=day,
                        currency="USD",
                        spend=spend,
                        impressions=1000,
                        clicks=30,
                        results=None,
                        result_indicator=None,
                        synced_at=synced,
                    )
                )


# ---- Import


async def test_a_csv_import_saves_totals_per_code_and_day_with_who_and_which_import(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,14,6,2", "doral-dec-01,2026-12-02,9,4,1")
    )

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["outcome"], report["applied"], report["via"]) == ("APPLIED", True, "CSV")
    assert (report["created"], report["updated"], report["unchanged"], report["refused"]) == (
        2,
        0,
        0,
        0,
    )
    assert report["rows"][0] == {
        "row": 2,
        "campaign_code": "doral-dec-01",
        "date": "2026-12-01",
        "result": "created",
        "counts": {"leads": 14, "screened": 6, "enrolled": 2},
        "previous": None,
        "reasons": [],
    }
    stored = await _stored(ads)
    assert [(r["date"], r["leads"], r["screened"], r["enrolled"]) for r in stored] == [
        ("2026-12-01", 14, 6, 2),
        ("2026-12-02", 9, 4, 1),
    ]
    assert {(r["source"], r["recorded_by"], r["version"]) for r in stored} == {
        (SOURCE, "publisher-a", 1)
    }
    assert {r["import_id"] for r in stored} == {report["import_id"]}
    revisions = await _revisions(connection, ads)
    assert [(r.version, r.previous_leads, r.recorded_by) for r in revisions] == [
        (1, None, "publisher-a"),
        (1, None, "publisher-a"),
    ]
    assert {str(r.import_id) for r in revisions} == {report["import_id"]}
    (audit,) = await _imports(ads)
    assert audit["import_id"] == report["import_id"]
    assert (audit["outcome"], audit["actor"], audit["created"], audit["row_count"]) == (
        "APPLIED",
        "publisher-a",
        2,
        2,
    )


async def test_json_rows_import_like_the_csv(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_json(
        ads,
        [
            {
                "campaign_code": "doral-dec-01",
                "date": "2026-12-03",
                "leads": 5,
                "screened": "3",
                "enrolled": 0,
            }
        ],
    )

    assert response.status_code == 200, response.text
    assert (response.json()["via"], response.json()["created"]) == ("JSON", 1)
    (stored,) = await _stored(ads)
    assert (stored["source"], stored["leads"], stored["screened"]) == ("Apply form", 5, 3)


async def test_a_dry_run_shows_what_would_change_and_saves_nothing(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(ads, _csv("doral-dec-01,2026-12-01,14,6,2"), dry_run=True)

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["outcome"], report["applied"], report["dry_run"]) == ("DRY_RUN", False, True)
    assert report["rows"][0]["result"] == "created"
    assert await _stored(ads) == []
    (audit,) = await _imports(ads)
    assert (audit["outcome"], audit["dry_run"], audit["created"]) == ("DRY_RUN", True, 1)


async def test_the_same_file_twice_changes_nothing_and_a_change_is_a_new_revision(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")
    body = _csv("doral-dec-01,2026-12-01,14,6,2", "doral-dec-01,2026-12-02,9,4,1")
    first = (await _post_csv(ads, body)).json()

    again = (await _post_csv(ads, body)).json()

    assert (again["outcome"], again["created"], again["unchanged"]) == ("APPLIED", 0, 2)
    assert again["file_sha256"] == first["file_sha256"]
    assert len(await _revisions(connection, ads)) == 2
    assert {r["import_id"] for r in await _stored(ads)} == {first["import_id"]}

    changed = (await _post_csv(ads, _csv("doral-dec-01,2026-12-01,15,7,3"), sub="admin-a")).json()

    assert (changed["updated"], changed["rows"][0]["previous"]) == (
        1,
        {"leads": 14, "screened": 6, "enrolled": 2},
    )
    day_one = next(r for r in await _stored(ads) if r["date"] == "2026-12-01")
    assert (day_one["leads"], day_one["version"], day_one["recorded_by"]) == (15, 2, "admin-a")
    assert day_one["import_id"] == changed["import_id"]
    latest = (await _revisions(connection, ads))[1]
    assert (latest.version, latest.previous_leads, latest.leads, latest.recorded_by) == (
        2,
        14,
        15,
        "admin-a",
    )
    assert len(await _imports(ads)) == 3


@pytest.mark.parametrize(
    ("header", "patient"),
    [
        ("campaign_code,date,leads,screened,enrolled,patient_name", ["patient_name"]),
        ("campaign_code,Date of Birth,date,leads,screened,enrolled", ["date_of_birth"]),
        ("campaign_code,date,leads,screened,enrolled,Email,MRN", ["email", "mrn"]),
        ("campaign_code,date,leads,screened,enrolled,phone", ["phone"]),
    ],
)
async def test_a_file_with_patient_data_columns_is_refused_whole_and_audited(
    ads: Ads, header: str, patient: list[str]
) -> None:
    await _run(ads, "doral-dec-01")
    cells = "doral-dec-01,2026-12-01,14,6,2," + ",".join("x" for _ in patient)

    response = await _post_csv(ads, f"{header}\n{cells}\n")

    assert response.status_code == 422, response.text
    error = response.json()
    assert error["code"] == "RECRUITMENT_FILE_REJECTED"
    assert error["details"]["reason"] == "PATIENT_DATA_COLUMNS"
    assert error["details"]["patient_data_columns"] == sorted(patient)
    assert await _stored(ads) == []
    (audit,) = await _imports(ads)
    assert audit["import_id"] == error["details"]["import_id"]
    assert (audit["outcome"], audit["refusal_reason"]) == ("REFUSED", "PATIENT_DATA_COLUMNS")


async def test_json_with_a_patient_key_or_another_column_is_refused(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")
    row = {"campaign_code": "doral-dec-01", "date": "2026-12-01", "leads": 1, "screened": 1}

    patient = await _post_json(ads, [{**row, "enrolled": 0, "phone_number": "x"}])
    other = await _post_json(ads, [{**row, "enrolled": 0, "notes": "x"}])
    missing = await _post_json(ads, [row])

    assert patient.status_code == 422, patient.text
    assert patient.json()["details"]["patient_data_columns"] == ["phone_number"]
    assert other.json()["details"]["reason"] == "COLUMNS_NOT_AGREED"
    assert other.json()["details"]["unknown_columns"] == ["notes"]
    assert missing.json()["details"]["missing_columns"] == ["enrolled"]
    assert sorted(a["refusal_reason"] for a in await _imports(ads)) == [
        "COLUMNS_NOT_AGREED",
        "COLUMNS_NOT_AGREED",
        "PATIENT_DATA_COLUMNS",
    ]


@pytest.mark.parametrize(
    ("body", "content_type", "reason"),
    [
        ("leads,screened\n1,1\n", "text/csv", "COLUMNS_NOT_AGREED"),
        (HEADER + "\n", "text/csv", "EMPTY"),
        ("", "text/csv", "NO_HEADER"),
        (_csv("doral-dec-01,2026-12-01,1,1"), "text/csv", "ROW_LENGTH"),
        (_csv("doral-dec-01,2026-12-01,1,1,1"), "application/json", "NOT_CSV"),
    ],
)
async def test_files_that_are_not_the_agreed_csv_are_refused(
    ads: Ads, body: str, content_type: str, reason: str
) -> None:
    response = await _post_csv(ads, body, content_type=content_type)

    assert response.status_code == 422, response.text
    assert response.json()["details"]["reason"] == reason
    assert (await _imports(ads))[0]["refusal_reason"] == reason


async def test_unknown_campaign_codes_are_reported_and_nothing_is_saved(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,14,6,2", "nrc-000000000000,2026-12-01,3,1,0")
    )

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["outcome"], report["applied"], report["refused"]) == ("REFUSED", False, 1)
    assert report["unknown_campaign_codes"] == ["nrc-000000000000"]
    assert report["rows"][0]["result"] == "created"
    assert report["rows"][1]["reasons"] == [
        "campaign code nrc-000000000000 is not on any ad run you can see"
    ]
    assert await _stored(ads) == []
    (audit,) = await _imports(ads)
    assert (audit["outcome"], audit["unknown_campaign_codes"]) == (
        "REFUSED",
        ["nrc-000000000000"],
    )


async def test_codes_of_runs_the_importer_cannot_see_are_unknown_to_them(ads: Ads) -> None:
    # publisher-a2 is not in the group of the Pages the ads run on (NRC-31).
    await _run(ads, "doral-dec-01")

    report = (
        await _post_csv(ads, _csv("doral-dec-01,2026-12-01,1,1,1"), sub="publisher-a2")
    ).json()

    assert report["unknown_campaign_codes"] == ["doral-dec-01"]
    assert report["applied"] is False


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ("doral-dec-01,2026-12-01,-1,0,0", "leads must be a whole number from 0 to 10000000"),
        ("doral-dec-01,2026-12-01,1.5,0,0", "leads must be a whole number from 0 to 10000000"),
        ("doral-dec-01,2026-12-01,5,6,0", "screened (6) is more than leads (5)"),
        ("doral-dec-01,2026-12-01,5,3,4", "enrolled (4) is more than screened (3)"),
        ("doral-dec-01,2026-02-30,1,1,1", "date is not a real date"),
        ("doral-dec-01,01/12/2026,1,1,1", "date must be YYYY-MM-DD"),
        ("doral dec,2026-12-01,1,1,1", "campaign_code must be 1 to 64 letters, digits, '-' or '_'"),
        ("doral-dec-01,2099-01-01,1,1,1", "date 2099-01-01 is in the future"),
    ],
)
async def test_invalid_counts_dates_and_codes_are_reported_per_row(
    ads: Ads, row: str, reason: str
) -> None:
    await _run(ads, "doral-dec-01")

    report = (await _post_csv(ads, _csv("doral-dec-01,2026-12-02,3,2,1", row))).json()

    assert (report["outcome"], report["refused"]) == ("REFUSED", 1)
    assert report["rows"][1]["result"] == "refused"
    assert reason in report["rows"][1]["reasons"]
    assert await _stored(ads) == []


async def test_the_same_code_and_day_twice_in_one_file_is_refused(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    report = (
        await _post_csv(ads, _csv("doral-dec-01,2026-12-01,3,2,1", "doral-dec-01,2026-12-01,4,2,1"))
    ).json()

    assert report["rows"][1]["reasons"] == ["doral-dec-01 on 2026-12-01 is also on row 2"]
    assert report["applied"] is False


async def test_only_roles_that_manage_ads_import_and_readers_follow_the_ad_results(
    ads: Ads,
) -> None:
    await _run(ads, "doral-dec-01")
    body = _csv("doral-dec-01,2026-12-01,3,2,1")

    refused = [await _post_csv(ads, body, sub=sub) for sub in ("creator-a", "reviewer-a")]
    admin = await _post_csv(ads, body, sub="admin-a")

    anonymous = await ads.client.post(
        IMPORT_CSV,
        params={"source": SOURCE},
        content=body.encode(),
        headers={"X-Tenant-Id": str(ads.tenant)},
    )

    assert anonymous.status_code == 401
    assert [r.status_code for r in refused] == [403, 403]
    assert admin.status_code == 200, admin.text
    reviewer_imports = await ads.client.get(f"{RESULTS}/imports", headers=ads.headers("reviewer-a"))
    assert reviewer_imports.status_code == 403
    # Anyone who may read the ad run's results reads its totals.
    assert len(await _stored(ads, "reviewer-a")) == 1
    # Refused callers leave no audit entry: they never reached the import.
    assert len(await _imports(ads)) == 1


async def test_recruitment_results_are_tenant_isolated(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")
    assert (await _post_csv(ads, _csv("doral-dec-01,2026-12-01,3,2,1"))).json()["applied"]
    other_tenant = ads.scene.world.b.tenant_id
    other = ads.scene.auth("publisher-b", other_tenant, **{"Content-Type": "text/csv"})

    response = await ads.client.post(
        IMPORT_CSV,
        headers=other,
        params={"source": SOURCE, "dry_run": "true"},
        content=_csv("doral-dec-01,2026-12-01,9,9,9").encode(),
    )
    listed = await ads.client.get(
        RESULTS,
        headers=ads.scene.auth("admin-b", other_tenant),
        params={"from_date": "2026-12-01", "to_date": "2026-12-31"},
    )

    # Tenant A's code is unknown in tenant B, and nothing of A's shows there.
    assert response.json()["unknown_campaign_codes"] == ["doral-dec-01"]
    assert listed.json()["items"] == []
    # The database hides A's rows from B (RLS), whatever the query.
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, other_tenant)
    for table in TABLES:
        # Table names are the constants above, never input.
        query = text(f"SELECT count(*) FROM {table} WHERE tenant_id = :a")  # noqa: S608
        assert await connection.scalar(query, {"a": ads.tenant}) == 0
    grants = await owner_sql(
        connection,
        ads.tenant,
        "SELECT table_name, privilege_type FROM information_schema.role_table_grants"
        " WHERE grantee = :role AND table_name LIKE 'recruitment_result%'",
        {"role": APP_ROLE},
    )
    assert {(g.table_name, g.privilege_type) for g in grants} == {
        ("recruitment_result_imports", "SELECT"),
        ("recruitment_result_imports", "INSERT"),
        ("recruitment_results", "SELECT"),
        ("recruitment_results", "INSERT"),
        ("recruitment_results", "UPDATE"),
        ("recruitment_result_revisions", "SELECT"),
        ("recruitment_result_revisions", "INSERT"),
    }


# ---- Figures


async def test_run_results_show_imported_totals_and_cost_per_enrolled(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    url = f"{API}/ad-runs/{run['ad_run_id']}/results"
    await _ad_spend(
        connection,
        ads,
        run,
        {date(2026, 12, 1): Decimal("4.10"), date(2026, 12, 2): Decimal("6.25")},
    )

    before = (await ads.client.get(url, headers=ads.headers())).json()["recruitment"]
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,14,6,2", "doral-dec-01,2026-12-02,9,4,1"))
    after = (await ads.client.get(url, headers=ads.headers())).json()["recruitment"]

    assert before["status"] == "NOT_REPORTED"
    assert (before["leads"], before["enrolled"], before["cost_per_enrolled"]) == (None, None, None)
    assert after["status"] == "REPORTED"
    assert (after["leads"], after["screened"], after["enrolled"]) == (23, 10, 3)
    # $10.35 over 3 enrolled.
    assert (after["spend"], after["cost_per_enrolled"]) == ("10.35", "3.45")
    assert (after["days_reported"], after["first_day"], after["last_day"]) == (
        2,
        "2026-12-01",
        "2026-12-02",
    )


async def test_zero_enrolled_is_reported_with_no_cost_per_enrolled(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    await _ad_spend(connection, ads, run, {date(2026, 12, 1): Decimal("4.10")})
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,6,2,0"))

    figures = (
        await ads.client.get(f"{API}/ad-runs/{run['ad_run_id']}/results", headers=ads.headers())
    ).json()["recruitment"]

    assert (figures["status"], figures["leads"], figures["enrolled"]) == ("REPORTED", 6, 0)
    assert (figures["spend"], figures["cost_per_enrolled"]) == ("4.10", None)


async def test_campaigns_and_ads_of_the_ad_spend_pages_carry_their_codes_totals(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    days = {date(2026, 12, 1): Decimal("4.10"), date(2026, 12, 2): Decimal("6.25")}
    await _ad_spend(connection, ads, run, days)
    await _synced_campaign(connection, ads, run)
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,14,6,2", "doral-dec-01,2026-12-09,5,5,5"))
    window = {"from_date": "2026-12-01", "to_date": "2026-12-07"}
    admin = ads.headers("admin-a")
    base = f"{API}/social-sets/{ads.set_id}"

    summary = (await ads.client.get(f"{base}/ad-spend", headers=admin, params=window)).json()
    campaigns = (await ads.client.get(f"{base}/ad-campaigns", headers=admin, params=window)).json()
    ad_rows = (
        await ads.client.get(
            f"{base}/ad-campaigns/{run['meta']['campaign_id']}/ads", headers=admin, params=window
        )
    ).json()

    # Only the window's days: 9 Dec's totals are outside it.
    expected = {"status": "REPORTED", "leads": 14, "screened": 6, "enrolled": 2}
    for figures in (
        summary["recruitment"],
        campaigns["items"][0]["recruitment"],
        ad_rows["items"][0]["recruitment"],
    ):
        assert {key: figures[key] for key in expected} == expected
        assert (figures["spend"], figures["cost_per_enrolled"]) == ("10.35", "5.18")
    assert summary["pending"] == []


async def test_per_study_and_per_site_figures_add_each_code_once(
    ads: Ads, connection: AsyncConnection
) -> None:
    first = await _run(ads, "doral-dec-01")
    second = await _run(ads, "doral-dec-02")
    await _ad_spend(connection, ads, first, {date(2026, 12, 1): Decimal("10.00")})
    await _ad_spend(connection, ads, second, {date(2026, 12, 1): Decimal("5.00")})
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,10,5,2", "doral-dec-02,2026-12-01,6,3,1"))
    url = f"{RESULTS}/summary"
    window = {"from_date": "2026-12-01", "to_date": "2026-12-07"}

    body = (await ads.client.get(url, headers=ads.headers(), params=window)).json()
    empty = (
        await ads.client.get(
            url, headers=ads.headers(), params={"from_date": "2026-11-01", "to_date": "2026-11-30"}
        )
    ).json()

    (study,) = body["studies"]
    assert (study["study_id"], study["ad_runs"], study["currency"]) == (
        str(ads.scene.world.a.study_id),
        2,
        "USD",
    )
    figures = study["recruitment"]
    assert (figures["leads"], figures["screened"], figures["enrolled"]) == (16, 8, 3)
    assert (figures["spend"], figures["cost_per_enrolled"]) == ("15.00", "5.00")
    (site,) = body["sites"]
    assert (site["site_key"], site["site_label"], site["recruitment"]) == (
        "doral",
        SITE.label,
        figures,
    )
    # A window without imports: not reported, never zeros.
    assert empty["studies"][0]["recruitment"]["status"] == "NOT_REPORTED"
    assert empty["studies"][0]["recruitment"]["leads"] is None
    other = await ads.client.get(
        url, headers=ads.scene.auth("admin-b", ads.scene.world.b.tenant_id), params=window
    )
    assert other.json() == {**window, "studies": [], "sites": []}


async def _synced_campaign(connection: AsyncConnection, ads: Ads, run: dict[str, Any]) -> None:
    # The run's campaign and ad as NRC-54's sync lists them, with the days it covered.
    now = datetime(2026, 12, 9, 9, tzinfo=UTC)
    set_id = UUID(ads.set_id)
    async with owner_session(connection, ads.tenant) as db:
        db.add(
            AdSpendSync(
                tenant_id=ads.tenant,
                social_set_id=set_id,
                ad_account_id=AD_ACCOUNT,
                last_synced_at=now,
                last_attempt_at=now,
                synced_from_date=date(2026, 11, 10),
                synced_to_date=date(2026, 12, 8),
            )
        )
        db.add(
            AdCampaign(
                tenant_id=ads.tenant,
                social_set_id=set_id,
                ad_account_id=AD_ACCOUNT,
                meta_campaign_id=run["meta"]["campaign_id"],
                name="NRC run",
                objective="OUTCOME_TRAFFIC",
                configured_status="ACTIVE",
                effective_status="ACTIVE",
                currency="USD",
                budget_type=BudgetType.NONE,
                budget_level=BudgetLevel.NONE,
                budget_amount=None,
                start_time=None,
                stop_time=None,
                lifetime_spend=Decimal("10.35"),
                pacing_state=PacingState.NO_BUDGET,
                pacing_evaluated_at=now,
                first_seen_at=now - timedelta(days=8),
                last_seen_at=now,
            )
        )
        db.add(
            AdCampaignAd(
                tenant_id=ads.tenant,
                social_set_id=set_id,
                ad_account_id=AD_ACCOUNT,
                meta_ad_id=run["meta"]["ad_id"],
                meta_campaign_id=run["meta"]["campaign_id"],
                meta_adset_id=run["meta"]["ad_set_id"],
                name="NRC run ad",
                configured_status="ACTIVE",
                effective_status="ACTIVE",
                first_seen_at=now - timedelta(days=8),
                last_seen_at=now,
            )
        )


# ---- Migration


async def _tables(test_env: IntegrationEnv) -> dict[str, bool]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT relname, relrowsecurity AND relforcerowsecurity FROM pg_class"
                    " WHERE relkind = 'r' AND relname = ANY(:names)"
                ),
                {"names": list(TABLES)},
            )
            return {row[0]: row[1] for row in rows}
    finally:
        await engine.dispose()


async def test_the_migration_downgrades_and_upgrades_cleanly(test_env: IntegrationEnv) -> None:
    # Runs on its own connections (no shared test transaction holds these tables).
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        try:
            # Alembic's env.py starts its own event loop, so it runs in a worker thread.
            await asyncio.to_thread(command.downgrade, config, DOWN_REVISION)
            after_downgrade = await _tables(test_env)
        finally:
            await asyncio.to_thread(command.upgrade, config, "head")
    after_upgrade = await _tables(test_env)

    assert after_downgrade == {}
    assert after_upgrade == dict.fromkeys(TABLES, True)
