# Recruitment results per campaign code and day (NRC-54, NRC-63): the one writer (source
# manual_import or recruitment_module), the admin's import (off by default), stage groups, the
# reporting day, the audit of every run, and the figures they feed: per ad run, per campaign and
# ad of the ad spend pages, and per study and site. Ads run on the fake Marketing API.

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routes.ad_runs import get_ads_runtime
from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.core.errors import UnmappedRecruitmentStageError
from app.db.session import bind_tenant
from app.models import AdCampaign, AdCampaignAd, AdDailyMetric, AdSpendSync
from app.models.ad_spend import BudgetLevel, BudgetType, MetricLevel, PacingState
from app.models.recruitment_results import ImportVia, ResultSource, StageGroup
from app.schemas.recruitment_results import RecruitmentCounts, RecruitmentImportReport
from app.services import ad_runs, recruitment_figures, recruitment_stages
from app.services.ad_audience import build_audience_policy
from app.services.recruitment_stages import STAGE_GROUPS, StageCount, record_stage_counts
from app.services.recruitment_writer import TotalsRow, WriteRun, write_totals
from tests.ad_world import AD_ACCOUNT, SITE, Ads, Clock, FakeMetaAds, build_ads
from tests.conftest import (
    APP_ROLE,
    ROOT,
    AuthHeaders,
    IntegrationEnv,
    Sessions,
    World,
    app_session,
    as_role,
    as_tenant_owner,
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
HEADER = "campaign_code,date,lead,contacted,screened,enrolled,not_eligible,lost"
LABEL = "December export"
GROUPS = [group.value for group in StageGroup]
# The revision before NRC-54's tables (analytics exports), the one before the stage groups, and
# the one before release batch 3b's whole stack (b7e41c9a5d38 .. fd50f2bfa90e sits on it).
TABLES_DOWN_REVISION = "301954e06776"
STAGE_GROUPS_DOWN_REVISION = "5c2f8e1a9d34"
BATCH_DOWN_REVISION = "c9e4b7a1d3f6"
TABLES = ("recruitment_result_imports", "recruitment_results", "recruitment_result_revisions")
# Test-only stage names: the real 16 eClinPro stages are not known yet (TODO in STAGE_GROUPS).
SYNTHETIC_STAGES = {
    "[test] lead in": StageGroup.LEAD,
    "[test] screen visit": StageGroup.SCREENED,
    "[test] randomized": StageGroup.ENROLLED,
}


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
def settings() -> list[Settings]:
    # Mutable holder: a test swaps in other settings before its requests.
    return [
        get_settings().model_copy(
            update={
                "ads_mode": "live",
                "ads_site_presets": {"doral": SITE},
                "ads_apply_hosts": ("apply.example.org",),
                "recruitment_import_enabled": True,
            }
        )
    ]


@pytest.fixture
def app_overrides(
    guard: FakeGuard, fake_ads: FakeMetaAds, clock: Clock, settings: list[Settings]
) -> dict[Callable[..., object], Callable[..., object]]:
    runtime = ad_runs.AdsRuntime(
        api=fake_ads,
        cipher=CIPHER,
        settings=settings[0],
        audience=build_audience_policy(settings[0]),
        guard=guard,
        clock=clock,
        media=FakeMedia(),
    )
    return {
        get_approval_guard: lambda: guard,
        get_ads_runtime: lambda: runtime,
        get_settings: lambda: settings[0],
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


def _counts(*values: int) -> dict[str, int]:
    return dict(zip(GROUPS, values, strict=True))


async def _post_csv(
    ads: Ads,
    body: str,
    *,
    dry_run: bool = False,
    sub: str = "admin-a",
    content_type: str = "text/csv",
) -> httpx.Response:
    return await ads.client.post(
        IMPORT_CSV,
        headers=ads.headers(sub, **{"Content-Type": content_type}),
        params={"label": LABEL, "dry_run": str(dry_run).lower()},
        content=body.encode(),
    )


async def _post_json(
    ads: Ads, rows: list[dict[str, Any]], *, dry_run: bool = False, sub: str = "admin-a"
) -> httpx.Response:
    return await ads.client.post(
        IMPORT,
        headers=ads.headers(sub),
        json={"label": "Apply form tally", "dry_run": dry_run, "rows": rows},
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


async def _imports(ads: Ads, sub: str = "admin-a") -> list[dict[str, Any]]:
    response = await ads.client.get(f"{RESULTS}/imports", headers=ads.headers(sub))
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def _revisions(connection: AsyncConnection, ads: Ads) -> list[Any]:
    return await owner_sql(
        connection,
        ads.tenant,
        "SELECT campaign_code, result_date, version, lead, enrolled, previous_lead,"
        " previous_lost, source, recorded_by, import_id"
        " FROM recruitment_result_revisions ORDER BY result_date, version",
    )


async def _figures(ads: Ads, run: dict[str, Any]) -> dict[str, Any]:
    response = await ads.client.get(
        f"{API}/ad-runs/{run['ad_run_id']}/results", headers=ads.headers()
    )
    assert response.status_code == 200, response.text
    figures: dict[str, Any] = response.json()["recruitment"]
    # The deprecated top-level leads Web #27 reads is always a copy: null while unknown, never 0.
    assert response.json()["leads"] == figures["leads"]
    return figures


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


def _module_run(tenant: UUID) -> WriteRun:
    return WriteRun(
        tenant_id=tenant,
        actor=recruitment_stages.MODULE_ACTOR,
        source=ResultSource.RECRUITMENT_MODULE,
        via=ImportVia.MODULE,
        label=recruitment_stages.MODULE_LABEL,
        dry_run=False,
        digest="0" * 64,
    )


async def _module_write(
    connection: AsyncConnection, ads: Ads, rows: list[TotalsRow]
) -> RecruitmentImportReport:
    # What the recruitment module does: a session bound to the tenant, as the API's role.
    async with app_session(connection) as db:
        await bind_tenant(db, ads.tenant)
        return await write_totals(db, _module_run(ads.tenant), rows)


async def _module_stages(
    connection: AsyncConnection,
    ads: Ads,
    counts: list[StageCount],
    stage_groups: dict[str, StageGroup] | None = None,
) -> RecruitmentImportReport:
    async with app_session(connection) as db:
        await bind_tenant(db, ads.tenant)
        if stage_groups is None:
            return await record_stage_counts(db, ads.tenant, counts)
        return await record_stage_counts(db, ads.tenant, counts, stage_groups=stage_groups)


# ---- The writer and the recruitment module


async def test_the_recruitment_module_writes_through_the_writer_and_ad_results_show_it(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    await _ad_spend(
        connection,
        ads,
        run,
        {date(2026, 12, 1): Decimal("4.10"), date(2026, 12, 2): Decimal("6.25")},
    )

    report = await _module_write(
        connection,
        ads,
        [
            TotalsRow(
                1,
                "doral-dec-01",
                date(2026, 12, 1),
                RecruitmentCounts(**_counts(14, 9, 6, 2, 3, 1)),
            ),
            TotalsRow(
                2, "doral-dec-01", date(2026, 12, 2), RecruitmentCounts(**_counts(9, 5, 4, 1, 1, 0))
            ),
        ],
    )

    assert (report.outcome, report.source, report.via, report.created) == (
        "APPLIED",
        ResultSource.RECRUITMENT_MODULE,
        ImportVia.MODULE,
        2,
    )
    figures = await _figures(ads, run)
    assert figures["status"] == "REPORTED"
    assert (figures["leads"], figures["screened"], figures["enrolled"]) == (23, 10, 3)
    # $10.35 over 3 enrolled.
    assert (figures["spend"], figures["cost_per_enrolled"]) == ("10.35", "3.45")
    stored = await _stored(ads)
    assert stored[0]["counts"] == _counts(14, 9, 6, 2, 3, 1)
    assert {(r["source"], r["recorded_by"]) for r in stored} == {
        ("recruitment_module", "nrc-connect-recruitment")
    }
    (audit,) = await _imports(ads)
    assert (audit["source"], audit["via"], audit["label"]) == (
        "recruitment_module",
        "MODULE",
        "NRC Connect recruitment module",
    )
    revisions = await _revisions(connection, ads)
    assert {r.source for r in revisions} == {"recruitment_module"}


async def test_not_reported_stays_until_there_is_data_never_zero(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    await _ad_spend(connection, ads, run, {date(2026, 12, 1): Decimal("4.10")})

    before = await _figures(ads, run)
    # A run whose only row is another tenant's or an outside ad's code records nothing.
    skipped = await _module_write(
        connection,
        ads,
        [
            TotalsRow(
                1,
                "made-in-ads-manager",
                date(2026, 12, 1),
                RecruitmentCounts(**_counts(5, 0, 0, 0, 0, 0)),
            )
        ],
    )
    after = await _figures(ads, run)

    assert skipped.skipped == 1
    for figures in (before, after):
        assert figures["status"] == "NOT_REPORTED"
        assert (figures["leads"], figures["screened"], figures["enrolled"]) == (None, None, None)
        assert (figures["cost_per_enrolled"], figures["days_reported"]) == (None, 0)
    # Spend is still shown: only the recruitment counts are unknown.
    assert after["spend"] == "4.10"


async def test_stage_counts_land_on_the_ad_accounts_reporting_day_like_spend(
    ads: Ads, connection: AsyncConnection
) -> None:
    # The ad account is on America/New_York (UTC-5 in December), as its spend days are.
    run = await _run(ads, "doral-dec-01")
    await _ad_spend(
        connection,
        ads,
        run,
        {date(2026, 12, 1): Decimal("8.00"), date(2026, 12, 2): Decimal("3.00")},
    )
    late_on_the_1st = datetime(2026, 12, 2, 3, 30, tzinfo=UTC)  # 22:30 on 1 Dec in New York
    morning_of_the_2nd = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)

    report = await _module_stages(
        connection,
        ads,
        [
            StageCount("doral-dec-01", "[test] lead in", late_on_the_1st, 3),
            StageCount("doral-dec-01", "[test] screen visit", late_on_the_1st, 2),
            StageCount("doral-dec-01", "[test] randomized", late_on_the_1st, 2),
            StageCount("doral-dec-01", "[test] lead in", morning_of_the_2nd, 4),
            StageCount("doral-dec-01", "[test] lead in", morning_of_the_2nd, 1),
        ],
        SYNTHETIC_STAGES,
    )

    assert (report.created, report.source) == (2, ResultSource.RECRUITMENT_MODULE)
    stored = {r["date"]: r["counts"] for r in await _stored(ads)}
    assert stored == {
        "2026-12-01": _counts(3, 0, 2, 2, 0, 0),
        "2026-12-02": _counts(5, 0, 0, 0, 0, 0),
    }
    # 1 Dec alone: its totals and its spend, $8.00 over 2 enrolled.
    summary = await ads.client.get(
        f"{RESULTS}/summary",
        headers=ads.headers(),
        params={"from_date": "2026-12-01", "to_date": "2026-12-01"},
    )
    figures = summary.json()["studies"][0]["recruitment"]
    assert (figures["leads"], figures["enrolled"], figures["spend"]) == (3, 2, "8.00")
    assert figures["cost_per_enrolled"] == "4.00"


async def test_an_unmapped_stage_refuses_the_whole_call_and_writes_nothing(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")
    at = datetime(2026, 12, 1, 15, tzinfo=UTC)
    counts = [
        StageCount("doral-dec-01", "[test] lead in", at, 1),
        StageCount("doral-dec-01", "[test] not in the list", at, 1),
    ]

    with pytest.raises(UnmappedRecruitmentStageError, match="no stage group") as refused:
        await _module_stages(connection, ads, counts, SYNTHETIC_STAGES)
    # The real mapping is still a TODO, so every stage is refused, never guessed.
    with pytest.raises(UnmappedRecruitmentStageError) as unmapped:
        await _module_stages(connection, ads, counts[:1])

    assert refused.value.details == {"stages": ["[test] not in the list"]}
    assert unmapped.value.details == {"stages": ["[test] lead in"]}
    assert await _stored(ads) == []
    assert await _imports(ads) == []


def test_the_stage_mapping_only_names_stage_groups() -> None:
    # Fails as soon as a stage is mapped to anything but one of the six stored groups.
    assert all(isinstance(group, StageGroup) for group in STAGE_GROUPS.values())
    assert all(stage.strip() == stage and stage for stage in STAGE_GROUPS)
    with pytest.raises(UnmappedRecruitmentStageError):
        recruitment_stages.group_of("[test] never mapped")


@pytest.mark.xfail(
    strict=True, reason="TODO(NRC-54): the 16 eClinPro stage names are not known yet (Prabhu)"
)
def test_every_one_of_the_16_recruitment_stages_is_mapped() -> None:
    # Strict: once the list is filled in this passes, the xfail fails, and the mark must go.
    assert len(STAGE_GROUPS) == 16
    assert set(STAGE_GROUPS.values()) == set(StageGroup)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"occurred_at": datetime(2026, 12, 1, 15)}, "time zone"),  # noqa: DTZ001  naive on purpose
        ({"count": -1}, "count must be"),
        ({"campaign_code": "doral dec"}, "campaign_code"),
    ],
)
def test_stage_counts_carry_only_a_code_an_aware_moment_and_a_count(
    changes: dict[str, Any], message: str
) -> None:
    fields: dict[str, Any] = {
        "campaign_code": "doral-dec-01",
        "stage": "[test] lead in",
        "occurred_at": datetime(2026, 12, 1, 15, tzinfo=UTC),
        "count": 1,
    }

    with pytest.raises(ValueError, match=message):
        StageCount(**{**fields, **changes})


# ---- The manual import


async def test_a_csv_import_saves_totals_per_code_and_day_with_source_and_who(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,14,9,6,2,3,1", "doral-dec-01,2026-12-02,9,5,4,1,1,0")
    )

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["outcome"], report["applied"], report["via"], report["source"]) == (
        "APPLIED",
        True,
        "CSV",
        "manual_import",
    )
    assert (report["created"], report["updated"], report["skipped"], report["refused"]) == (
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
        "counts": _counts(14, 9, 6, 2, 3, 1),
        "previous": None,
        "reasons": [],
    }
    stored = await _stored(ads)
    assert [(r["date"], r["counts"]) for r in stored] == [
        ("2026-12-01", _counts(14, 9, 6, 2, 3, 1)),
        ("2026-12-02", _counts(9, 5, 4, 1, 1, 0)),
    ]
    assert {(r["source"], r["recorded_by"], r["version"]) for r in stored} == {
        ("manual_import", "admin-a", 1)
    }
    assert {r["import_id"] for r in stored} == {report["import_id"]}
    revisions = await _revisions(connection, ads)
    assert [(r.version, r.previous_lead, r.source, r.recorded_by) for r in revisions] == [
        (1, None, "manual_import", "admin-a"),
        (1, None, "manual_import", "admin-a"),
    ]
    (audit,) = await _imports(ads)
    assert audit["import_id"] == report["import_id"]
    assert (audit["outcome"], audit["actor"], audit["label"], audit["row_count"]) == (
        "APPLIED",
        "admin-a",
        LABEL,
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
                **_counts(5, 4, 3, 0, 1, 0),
                "screened": "3",
            }
        ],
    )

    assert response.status_code == 200, response.text
    assert (response.json()["via"], response.json()["created"]) == ("JSON", 1)
    (stored,) = await _stored(ads)
    assert (stored["source"], stored["counts"]["lead"], stored["counts"]["screened"]) == (
        "manual_import",
        5,
        3,
    )


async def test_a_dry_run_shows_what_would_change_and_saves_nothing(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(ads, _csv("doral-dec-01,2026-12-01,14,9,6,2,3,1"), dry_run=True)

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
    body = _csv("doral-dec-01,2026-12-01,14,9,6,2,3,1", "doral-dec-01,2026-12-02,9,5,4,1,1,0")
    first = (await _post_csv(ads, body)).json()

    again = (await _post_csv(ads, body)).json()

    assert (again["outcome"], again["created"], again["unchanged"]) == ("APPLIED", 0, 2)
    assert again["file_sha256"] == first["file_sha256"]
    assert len(await _revisions(connection, ads)) == 2
    assert {r["import_id"] for r in await _stored(ads)} == {first["import_id"]}

    changed = (await _post_csv(ads, _csv("doral-dec-01,2026-12-01,15,9,7,3,3,2"))).json()

    assert (changed["updated"], changed["rows"][0]["previous"]) == (
        1,
        _counts(14, 9, 6, 2, 3, 1),
    )
    day_one = next(r for r in await _stored(ads) if r["date"] == "2026-12-01")
    assert (day_one["counts"]["lead"], day_one["version"]) == (15, 2)
    assert day_one["import_id"] == changed["import_id"]
    latest = (await _revisions(connection, ads))[1]
    assert (latest.version, latest.previous_lead, latest.lead, latest.previous_lost) == (
        2,
        14,
        15,
        1,
    )
    assert len(await _imports(ads)) == 3


async def test_rows_of_ads_made_outside_the_app_are_skipped_and_listed_not_refused(
    ads: Ads,
) -> None:
    await _run(ads, "doral-dec-01")

    response = await _post_csv(
        ads,
        _csv(
            "doral-dec-01,2026-12-01,14,9,6,2,3,1",
            "made-in-ads-manager,2026-12-01,3,1,1,0,0,0",
            "made-in-ads-manager,2026-12-02,2,1,0,0,0,0",
        ),
    )

    assert response.status_code == 200, response.text
    report = response.json()
    assert (report["outcome"], report["applied"], report["created"], report["skipped"]) == (
        "APPLIED",
        True,
        1,
        2,
    )
    assert report["unknown_campaign_codes"] == ["made-in-ads-manager"]
    assert [r["result"] for r in report["rows"]] == ["created", "skipped", "skipped"]
    assert report["rows"][1]["reasons"] == [
        "campaign code made-in-ads-manager is on no ad run here; row skipped"
    ]
    assert [r["campaign_code"] for r in await _stored(ads)] == ["doral-dec-01"]
    (audit,) = await _imports(ads)
    assert (audit["outcome"], audit["skipped"], audit["unknown_campaign_codes"]) == (
        "APPLIED",
        2,
        ["made-in-ads-manager"],
    )


@pytest.mark.parametrize(
    ("header", "patient"),
    [
        (f"{HEADER},patient_name", ["patient_name"]),
        (f"Date of Birth,{HEADER}", ["date_of_birth"]),
        (f"{HEADER},Email,MRN", ["email", "mrn"]),
        (f"{HEADER},phone", ["phone"]),
    ],
)
async def test_a_file_with_patient_data_columns_is_refused_whole_and_audited(
    ads: Ads, header: str, patient: list[str]
) -> None:
    await _run(ads, "doral-dec-01")
    cells = "doral-dec-01,2026-12-01,14,9,6,2,3,1," + ",".join("x" for _ in patient)

    response = await _post_csv(ads, f"{header}\n{cells}\n")

    assert response.status_code == 422, response.text
    error = response.json()
    assert error["code"] == "RECRUITMENT_FILE_REJECTED"
    assert error["details"]["reason"] == "PATIENT_DATA_COLUMNS"
    assert error["details"]["patient_data_columns"] == sorted(patient)
    assert await _stored(ads) == []
    (audit,) = await _imports(ads)
    assert audit["import_id"] == error["details"]["import_id"]
    assert (audit["outcome"], audit["refusal_reason"], audit["source"]) == (
        "REFUSED",
        "PATIENT_DATA_COLUMNS",
        "manual_import",
    )


async def test_json_with_a_patient_key_or_another_column_is_refused(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")
    row = {"campaign_code": "doral-dec-01", "date": "2026-12-01", **_counts(1, 1, 1, 0, 0, 0)}
    no_lost = {key: value for key, value in row.items() if key != "lost"}

    patient = await _post_json(ads, [{**row, "phone_number": "x"}])
    other = await _post_json(ads, [{**row, "notes": "x"}])
    missing = await _post_json(ads, [no_lost])

    assert patient.status_code == 422, patient.text
    assert patient.json()["details"]["patient_data_columns"] == ["phone_number"]
    assert other.json()["details"]["reason"] == "COLUMNS_NOT_AGREED"
    assert other.json()["details"]["unknown_columns"] == ["notes"]
    assert missing.json()["details"]["missing_columns"] == ["lost"]
    assert sorted(a["refusal_reason"] for a in await _imports(ads)) == [
        "COLUMNS_NOT_AGREED",
        "COLUMNS_NOT_AGREED",
        "PATIENT_DATA_COLUMNS",
    ]


@pytest.mark.parametrize(
    ("body", "content_type", "reason"),
    [
        (
            "campaign_code,date,leads,screened,enrolled\nx,2026-12-01,1,1,1\n",
            "text/csv",
            "COLUMNS_NOT_AGREED",
        ),
        (HEADER + "\n", "text/csv", "EMPTY"),
        ("", "text/csv", "NO_HEADER"),
        (_csv("doral-dec-01,2026-12-01,1,1,1"), "text/csv", "ROW_LENGTH"),
        (_csv("doral-dec-01,2026-12-01,1,1,1,1,1,1"), "application/json", "NOT_CSV"),
    ],
)
async def test_files_that_are_not_the_agreed_csv_are_refused(
    ads: Ads, body: str, content_type: str, reason: str
) -> None:
    response = await _post_csv(ads, body, content_type=content_type)

    assert response.status_code == 422, response.text
    assert response.json()["details"]["reason"] == reason
    assert (await _imports(ads))[0]["refusal_reason"] == reason


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ("doral-dec-01,2026-12-01,-1,0,0,0,0,0", "lead must be a whole number from 0 to 10000000"),
        ("doral-dec-01,2026-12-01,1.5,0,0,0,0,0", "lead must be a whole number from 0 to 10000000"),
        (
            "doral-dec-01,2026-12-01,1,0,0,0,x,0",
            "not_eligible must be a whole number from 0 to 10000000",
        ),
        ("doral-dec-01,2026-02-30,1,1,1,1,1,1", "date is not a real date"),
        ("doral-dec-01,01/12/2026,1,1,1,1,1,1", "date must be YYYY-MM-DD"),
        (
            "doral dec,2026-12-01,1,1,1,1,1,1",
            "campaign_code must be 1 to 64 letters, digits, '-' or '_'",
        ),
        ("doral-dec-01,2099-01-01,1,1,1,1,1,1", "date 2099-01-01 is in the future"),
    ],
)
async def test_invalid_counts_dates_and_codes_refuse_the_import(
    ads: Ads, row: str, reason: str
) -> None:
    await _run(ads, "doral-dec-01")

    report = (await _post_csv(ads, _csv("doral-dec-01,2026-12-02,3,2,2,1,0,0", row))).json()

    assert (report["outcome"], report["refused"]) == ("REFUSED", 1)
    assert report["rows"][1]["result"] == "refused"
    assert reason in report["rows"][1]["reasons"]
    assert await _stored(ads) == []


async def test_a_days_counts_need_not_be_a_funnel(ads: Ads) -> None:
    # Someone enrolled today may have been a lead last week: more enrolled than leads is fine.
    await _run(ads, "doral-dec-01")

    report = (await _post_csv(ads, _csv("doral-dec-01,2026-12-01,0,0,1,2,0,1"))).json()

    assert (report["outcome"], report["created"]) == ("APPLIED", 1)


async def test_the_same_code_and_day_twice_in_one_file_is_refused(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")

    report = (
        await _post_csv(
            ads, _csv("doral-dec-01,2026-12-01,3,2,2,1,0,0", "doral-dec-01,2026-12-01,4,2,2,1,0,0")
        )
    ).json()

    assert report["rows"][1]["reasons"] == ["doral-dec-01 on 2026-12-01 is also on row 2"]
    assert report["applied"] is False


async def test_a_manual_import_is_refused_while_switched_off(
    ads: Ads, settings: list[Settings]
) -> None:
    await _run(ads, "doral-dec-01")
    settings[0] = settings[0].model_copy(update={"recruitment_import_enabled": False})

    csv_file = await _post_csv(ads, _csv("doral-dec-01,2026-12-01,3,2,2,1,0,0"))
    rows = await _post_json(
        ads, [{"campaign_code": "doral-dec-01", "date": "2026-12-01", **_counts(1, 0, 0, 0, 0, 0)}]
    )
    patient = await _post_csv(ads, f"{HEADER},patient_name\nx,2026-12-01,1,1,1,1,1,1,x\n")

    for response in (csv_file, rows, patient):
        assert response.status_code == 501, response.text
        assert response.json()["code"] == "RECRUITMENT_IMPORT_DISABLED"
    # Nothing read, nothing audited; reading what is stored still works.
    assert await _imports(ads) == []
    assert await _stored(ads) == []


async def test_only_admins_import_and_readers_follow_the_ad_results(ads: Ads) -> None:
    await _run(ads, "doral-dec-01")
    body = _csv("doral-dec-01,2026-12-01,3,2,2,1,0,0")

    refused = [
        await _post_csv(ads, body, sub=sub) for sub in ("publisher-a", "creator-a", "reviewer-a")
    ]
    admin = await _post_csv(ads, body, sub="admin-a")
    anonymous = await ads.client.post(
        IMPORT_CSV,
        params={"label": LABEL},
        content=body.encode(),
        headers={"X-Tenant-Id": str(ads.tenant)},
    )

    assert anonymous.status_code == 401
    assert [r.status_code for r in refused] == [403, 403, 403]
    assert admin.status_code == 200, admin.text
    publisher_imports = await ads.client.get(
        f"{RESULTS}/imports", headers=ads.headers("publisher-a")
    )
    assert publisher_imports.status_code == 403
    # Anyone who may read the ad run's results reads its totals.
    assert len(await _stored(ads, "reviewer-a")) == 1
    # Refused callers leave no audit entry: they never reached the import.
    assert len(await _imports(ads)) == 1


async def test_recruitment_results_are_tenant_isolated(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")
    assert (await _post_csv(ads, _csv("doral-dec-01,2026-12-01,3,2,2,1,0,0"))).json()["applied"]
    other_tenant = ads.scene.world.b.tenant_id
    other = ads.scene.auth("admin-b", other_tenant, **{"Content-Type": "text/csv"})

    response = await ads.client.post(
        IMPORT_CSV,
        headers=other,
        params={"label": LABEL, "dry_run": "true"},
        content=_csv("doral-dec-01,2026-12-01,9,9,9,9,9,9").encode(),
    )
    listed = await ads.client.get(
        RESULTS,
        headers=ads.scene.auth("admin-b", other_tenant),
        params={"from_date": "2026-12-01", "to_date": "2026-12-31"},
    )

    # Tenant A's code is on no ad run in tenant B: skipped there, and nothing of A's shows.
    assert response.json()["unknown_campaign_codes"] == ["doral-dec-01"]
    assert response.json()["rows"][0]["result"] == "skipped"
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


async def test_the_database_refuses_an_unknown_source_and_negative_counts(
    ads: Ads, connection: AsyncConnection
) -> None:
    await _run(ads, "doral-dec-01")
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,3,2,2,1,0,0"))
    checks = await owner_sql(
        connection,
        ads.tenant,
        "SELECT conrelid::regclass::text AS tbl, conname FROM pg_constraint"
        " WHERE contype = 'c' AND conrelid::regclass::text LIKE 'recruitment_result%'",
    )

    assert {(c.tbl, c.conname) for c in checks} == {
        ("recruitment_result_imports", "ck_recruitment_result_imports_source"),
        ("recruitment_results", "ck_recruitment_results_source"),
        ("recruitment_results", "ck_recruitment_results_counts_not_negative"),
        ("recruitment_result_revisions", "ck_recruitment_result_revisions_source"),
        ("recruitment_result_revisions", "ck_recruitment_result_revisions_counts_not_negative"),
    }
    async with as_tenant_owner(connection, ads.tenant):
        for change in ("source = 'eClinPro'", "lost = -1"):
            with pytest.raises(IntegrityError, match="violates check constraint"):
                async with connection.begin_nested():
                    # The changes are the constants above, never input.
                    await connection.execute(text(f"UPDATE recruitment_results SET {change}"))  # noqa: S608


# ---- Figures


async def test_run_results_show_imported_totals_and_cost_per_enrolled(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    await _ad_spend(
        connection,
        ads,
        run,
        {date(2026, 12, 1): Decimal("4.10"), date(2026, 12, 2): Decimal("6.25")},
    )

    before = await _figures(ads, run)
    await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,14,9,6,2,3,1", "doral-dec-01,2026-12-02,9,5,4,1,1,0")
    )
    after = await _figures(ads, run)

    assert before["status"] == "NOT_REPORTED"
    assert (before["leads"], before["enrolled"], before["cost_per_enrolled"]) == (None, None, None)
    assert after["status"] == "REPORTED"
    assert (after["leads"], after["screened"], after["enrolled"]) == (23, 10, 3)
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
    await _post_csv(ads, _csv("doral-dec-01,2026-12-01,6,4,2,0,1,0"))

    figures = await _figures(ads, run)

    assert (figures["status"], figures["leads"], figures["enrolled"]) == ("REPORTED", 6, 0)
    assert (figures["spend"], figures["cost_per_enrolled"]) == ("4.10", None)


async def test_the_deprecated_top_level_leads_tells_a_reported_zero_from_not_reported(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    url = f"{API}/ad-runs/{run['ad_run_id']}/results"

    before = (await ads.client.get(url, headers=ads.headers())).json()
    imported = await _post_csv(ads, _csv("doral-dec-01,2026-12-01,0,0,0,0,0,0"))
    after = (await ads.client.get(url, headers=ads.headers())).json()

    assert imported.status_code == 200, imported.text
    assert (before["leads"], before["recruitment"]["status"]) == (None, "NOT_REPORTED")
    assert (after["leads"], after["recruitment"]["status"]) == (0, "REPORTED")
    assert after["recruitment"]["leads"] == 0


async def test_campaigns_and_ads_of_the_ad_spend_pages_carry_their_codes_totals(
    ads: Ads, connection: AsyncConnection
) -> None:
    run = await _run(ads, "doral-dec-01")
    days = {date(2026, 12, 1): Decimal("4.10"), date(2026, 12, 2): Decimal("6.25")}
    await _ad_spend(connection, ads, run, days)
    await _synced_campaign(connection, ads, run)
    await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,14,9,6,2,3,1", "doral-dec-01,2026-12-09,5,5,5,5,0,0")
    )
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
    await _post_csv(
        ads, _csv("doral-dec-01,2026-12-01,10,8,5,2,1,0", "doral-dec-02,2026-12-01,6,4,3,1,0,1")
    )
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
    # A window without totals: not reported, never zeros.
    assert empty["studies"][0]["recruitment"]["status"] == "NOT_REPORTED"
    assert empty["studies"][0]["recruitment"]["leads"] is None
    other = await ads.client.get(
        url, headers=ads.scene.auth("admin-b", ads.scene.world.b.tenant_id), params=window
    )
    assert other.json() == {**window, "studies": [], "sites": []}


async def test_two_codes_on_the_same_date_are_one_day_while_the_counts_add_up(
    ads: Ads, connection: AsyncConnection
) -> None:
    # 7 Dec 2026 is a Monday. Code A reports Monday; code B reports Monday and Tuesday.
    first = await _run(ads, "doral-dec-01")
    second = await _run(ads, "doral-dec-02")
    await _ad_spend(connection, ads, first, {date(2026, 12, 7): Decimal("10.00")})
    await _ad_spend(
        connection,
        ads,
        second,
        {date(2026, 12, 7): Decimal("5.00"), date(2026, 12, 8): Decimal("5.00")},
    )
    await _synced_campaign(connection, ads, first)
    await _post_csv(
        ads,
        _csv(
            "doral-dec-01,2026-12-07,10,8,5,2,1,0",
            "doral-dec-02,2026-12-07,6,4,3,1,0,1",
            "doral-dec-02,2026-12-08,4,3,2,1,0,0",
        ),
    )
    window = {"from_date": "2026-12-07", "to_date": "2026-12-13"}
    admin = ads.headers("admin-a")

    summary = (
        await ads.client.get(f"{RESULTS}/summary", headers=ads.headers(), params=window)
    ).json()
    account = (
        await ads.client.get(
            f"{API}/social-sets/{ads.set_id}/ad-spend", headers=admin, params=window
        )
    ).json()

    (study,) = summary["studies"]
    (site,) = summary["sites"]
    for figures in (study["recruitment"], site["recruitment"], account["recruitment"]):
        assert (figures["leads"], figures["screened"], figures["enrolled"]) == (20, 10, 4)
        assert (figures["days_reported"], figures["first_day"], figures["last_day"]) == (
            2,
            "2026-12-07",
            "2026-12-08",
        )


def _totals(
    days: list[date], leads: int, screened: int, enrolled: int
) -> recruitment_figures.Totals:
    return recruitment_figures.Totals(
        dates=frozenset(days),
        leads=leads,
        screened=screened,
        enrolled=enrolled,
        last_recorded_at=datetime(2026, 12, 9, 9, tzinfo=UTC),
    )


def test_combined_codes_count_each_reporting_date_once_and_add_the_counts() -> None:
    monday, tuesday = date(2026, 12, 7), date(2026, 12, 8)
    by_code = {
        "code-a": _totals([monday], 10, 5, 2),
        "code-b": _totals([monday, tuesday], 10, 5, 2),
    }

    both = recruitment_figures.combined(by_code, ["code-a", "code-b", "code-a"])
    shown = recruitment_figures.figures(both, Decimal("40.00"))

    assert both is not None
    assert (both.days, both.first_day, both.last_day) == (2, monday, tuesday)
    assert (shown.leads, shown.screened, shown.enrolled) == (20, 10, 4)
    assert (shown.days_reported, shown.first_day, shown.last_day) == (2, monday, tuesday)
    assert shown.cost_per_enrolled == Decimal("10.00")


def test_codes_with_no_shared_dates_add_their_days() -> None:
    by_code = {
        "code-a": _totals([date(2026, 12, 7)], 1, 0, 0),
        "code-b": _totals([date(2026, 12, 8), date(2026, 12, 9)], 2, 0, 0),
    }

    both = recruitment_figures.combined(by_code, ["code-a", "code-b"])

    assert both is not None
    assert both.days == 3
    assert recruitment_figures.combined(by_code, ["code-c"]) is None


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


async def _tables(test_env: IntegrationEnv, names: tuple[str, ...] = TABLES) -> dict[str, bool]:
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
                {"names": list(names)},
            )
            return {row[0]: row[1] for row in rows}
    finally:
        await engine.dispose()


async def _version(test_env: IntegrationEnv) -> list[str]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(text("SELECT version_num FROM alembic_version"))
            return [row[0] for row in rows]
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
            start = await _version(test_env)
            await asyncio.to_thread(command.downgrade, config, STAGE_GROUPS_DOWN_REVISION)
            after_stage_groups = (await _version(test_env), await _tables(test_env))
            await asyncio.to_thread(command.downgrade, config, TABLES_DOWN_REVISION)
            after_downgrade = (await _version(test_env), await _tables(test_env))
        finally:
            await asyncio.to_thread(command.upgrade, config, "head")
    after_upgrade = (await _version(test_env), await _tables(test_env))

    assert after_stage_groups == ([STAGE_GROUPS_DOWN_REVISION], dict.fromkeys(TABLES, True))
    assert after_downgrade == ([TABLES_DOWN_REVISION], {})
    assert after_upgrade == (start, dict.fromkeys(TABLES, True))


async def test_the_whole_batch_stack_downgrades_and_upgrades_cleanly(
    test_env: IntegrationEnv,
) -> None:
    # Every step from the head back to c9e4b7a1d3f6 has a downgrade, so the combined tree rolls
    # back to the start of release batch 3b and forward again.
    config = Config(str(ROOT / "alembic.ini"))
    batch_tables = (*TABLES, "analytics_exports", "creative_media_items")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        try:
            start = await _version(test_env)
            before = await _tables(test_env, batch_tables)
            await asyncio.to_thread(command.downgrade, config, BATCH_DOWN_REVISION)
            after_downgrade = (await _version(test_env), await _tables(test_env, batch_tables))
        finally:
            await asyncio.to_thread(command.upgrade, config, "head")
    after_upgrade = (await _version(test_env), await _tables(test_env, batch_tables))

    assert before == dict.fromkeys(batch_tables, True)
    assert after_downgrade == ([BATCH_DOWN_REVISION], {})
    assert after_upgrade == (start, before)


async def _columns(test_env: IntegrationEnv, table: str) -> set[str]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
                {"t": table},
            )
            return {row[0] for row in rows}
    finally:
        await engine.dispose()


async def test_the_stage_groups_migration_downgrades_and_upgrades_cleanly(
    test_env: IntegrationEnv,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        try:
            await asyncio.to_thread(command.downgrade, config, STAGE_GROUPS_DOWN_REVISION)
            before = await _columns(test_env, "recruitment_results")
            before_imports = await _columns(test_env, "recruitment_result_imports")
        finally:
            await asyncio.to_thread(command.upgrade, config, "head")
    after = await _columns(test_env, "recruitment_results")
    after_imports = await _columns(test_env, "recruitment_result_imports")

    assert {"leads", "source"} <= before
    assert not {"lead", "contacted", "not_eligible", "lost"} & before
    assert "label" not in before_imports
    assert {*GROUPS, "source"} <= after
    assert "leads" not in after
    assert {"label", "source", "skipped_count"} <= after_imports
