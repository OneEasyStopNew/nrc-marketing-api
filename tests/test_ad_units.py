"""NRC-52 units with no database: the cap formula, the apply link, the Marketing API client
(over httpx.MockTransport, no network) and the ads settings."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.core.errors import AdNotAllowedError
from app.models.ad_runs import AdStep, BudgetType
from app.services.ad_budget import RunBudget, cap_breach, months_touched, worst_case_in_month
from app.services.ad_runs import apply_link
from app.services.providers.meta_ads_api import (
    AdSetSpec,
    CampaignSpec,
    CreativeSpec,
    HttpMetaAdsApi,
    MetaAdsError,
    SimulatedMetaAds,
    build_meta_ads_api,
)

# The settings every test needs (as in tests/test_config.py; test modules do not import each other).
REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
TOKEN = SecretStr("EAAG-unit-ad-token")
SECRET = SecretStr("unit-app-secret")
ACCOUNT = "900000000000001"
DEC_1 = datetime(2026, 12, 1, tzinfo=UTC)
JAN_1 = datetime(2027, 1, 1, tzinfo=UTC)


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def _daily(amount: int, start: datetime, end: datetime) -> RunBudget:
    return RunBudget(BudgetType.DAILY, amount, start, end)


# ---- The monthly cap formula (docs/ads.md)


def test_a_daily_budget_counts_its_days_plus_one_with_a_quarter_over() -> None:
    run = _daily(2_000, DEC_1 + timedelta(days=10), DEC_1 + timedelta(days=17))

    # 7 days -> (7 + 1) x 2000 x 5/4.
    assert worst_case_in_month(run, DEC_1) == 20_000


def test_a_part_day_counts_as_a_whole_day_and_rounds_up() -> None:
    run = _daily(333, DEC_1, DEC_1 + timedelta(hours=25))

    # 25 h -> 2 days + 1 -> ceil(333 x 3 x 1.25) = ceil(1248.75).
    assert worst_case_in_month(run, DEC_1) == 1_249


def test_a_lifetime_budget_counts_in_full_in_every_month_it_touches() -> None:
    run = RunBudget(
        BudgetType.LIFETIME, 30_000, JAN_1 - timedelta(days=2), JAN_1 + timedelta(days=3)
    )

    assert months_touched(run.start_at, run.end_at) == [DEC_1, JAN_1]
    assert worst_case_in_month(run, DEC_1) == 30_000
    assert worst_case_in_month(run, JAN_1) == 30_000


def test_a_daily_budget_across_new_year_is_split_by_utc_month() -> None:
    run = _daily(1_000, JAN_1 - timedelta(days=2), JAN_1 + timedelta(days=3))

    assert worst_case_in_month(run, DEC_1) == 3_750  # (2 + 1) x 1000 x 1.25
    assert worst_case_in_month(run, JAN_1) == 5_000  # (3 + 1) x 1000 x 1.25
    assert worst_case_in_month(run, datetime(2027, 2, 1, tzinfo=UTC)) == 0


def test_the_cap_names_the_first_month_it_would_be_passed() -> None:
    existing = [_daily(1_000, JAN_1, JAN_1 + timedelta(days=3))]  # 5,000 in January
    candidate = _daily(1_000, JAN_1 - timedelta(days=2), JAN_1 + timedelta(days=3))

    assert cap_breach(10_000, existing, candidate) is None
    breach = cap_breach(9_999, existing, candidate)

    assert breach is not None
    assert (breach.month, breach.cap, breach.committed, breach.requested) == (
        "2027-01",
        9_999,
        5_000,
        5_000,
    )


# ---- The apply link (NRC-63 seam)


def test_only_an_https_link_on_an_allow_listed_host_may_carry_an_ad() -> None:
    settings = _settings(ads_apply_hosts="apply.nrc-trials.org")

    assert apply_link(settings, None) is None
    assert (
        apply_link(settings, "https://apply.nrc-trials.org/s/knee-oa?site=doral")
        == "https://apply.nrc-trials.org/s/knee-oa?site=doral"
    )
    for link in (
        "http://apply.nrc-trials.org/s/knee-oa",
        "https://apply.nrc-trials.org.evil.example/s",
        "https://example.com/apply",
    ):
        with pytest.raises(AdNotAllowedError) as refused:
            apply_link(settings, link)
        assert refused.value.details is not None
        assert refused.value.details["reason"] == "APPLY_LINK_NOT_ALLOWED"


# ---- The live Marketing API client, over a mock transport


Handler = Callable[[httpx.Request], httpx.Response]


def _api(handler: Handler) -> HttpMetaAdsApi:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpMetaAdsApi(
        http, graph_base_url="https://graph.facebook.com", version="v26.0", app_secret=SECRET
    )


def _form(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


async def test_a_campaign_is_created_paused_with_no_special_category_and_a_proof() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "120000000000001"})

    created = await _api(handler).create_campaign(
        TOKEN, ACCOUNT, CampaignSpec(name="NRC-1 CAMPAIGN", objective="OUTCOME_ENGAGEMENT")
    )

    assert created == "120000000000001"
    (request,) = seen
    form = _form(request)
    assert str(request.url) == f"https://graph.facebook.com/v26.0/act_{ACCOUNT}/campaigns"
    assert form["status"] == "PAUSED"
    assert form["special_ad_categories"] == "[]"
    assert form["is_adset_budget_sharing_enabled"] == "false"
    assert len(form["appsecret_proof"]) == 64
    # The token travels in the header only, never in the URL or the form.
    assert request.headers["Authorization"] == f"Bearer {TOKEN.get_secret_value()}"
    assert TOKEN.get_secret_value() not in str(request.url)
    assert TOKEN.get_secret_value() not in request.content.decode()


async def test_an_ad_set_targets_a_radius_and_ages_without_audience_expansion() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(_form(request))
        return httpx.Response(200, json={"id": "120000000000002"})

    spec = AdSetSpec(
        name="NRC-1 AD_SET",
        campaign_id="120000000000001",
        budget_type=BudgetType.DAILY,
        budget_amount=2_000,
        start_at=DEC_1,
        end_at=DEC_1 + timedelta(days=7),
        optimization_goal="POST_ENGAGEMENT",
        latitude=Decimal("25.8195"),
        longitude=Decimal("-80.3553"),
        radius_miles=15,
        age_min=40,
        age_max=65,
    )
    await _api(handler).create_ad_set(TOKEN, ACCOUNT, spec)

    (form,) = seen
    targeting = json.loads(form["targeting"])
    assert form["status"] == "PAUSED"
    assert form["daily_budget"] == "2000"
    assert form["start_time"] == str(int(DEC_1.timestamp()))
    assert targeting["geo_locations"]["custom_locations"][0]["radius"] == 15
    assert targeting["geo_locations"]["custom_locations"][0]["distance_unit"] == "mile"
    assert (targeting["age_min"], targeting["age_max"]) == (40, 65)
    assert targeting["targeting_automation"] == {"advantage_audience": 0}


async def test_a_creative_carries_the_campaign_code_as_url_tags() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(_form(request))
        return httpx.Response(200, json={"id": "120000000000003"})

    await _api(handler).create_creative(
        TOKEN,
        ACCOUNT,
        CreativeSpec(name="NRC-1 CREATIVE", object_story_id="1_2", url_tags="nrc_cc=KOA-DORAL"),
    )

    assert seen[0]["object_story_id"] == "1_2"
    assert seen[0]["url_tags"] == "nrc_cc=KOA-DORAL"


async def test_a_rate_limit_is_a_certain_refusal_and_says_so() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "Application request limit reached", "code": 17}}
        )

    with pytest.raises(MetaAdsError) as refused:
        await _api(handler).set_status(TOKEN, "120000000000001", "ACTIVE")

    assert refused.value.rate_limited
    assert not refused.value.maybe_applied
    assert refused.value.code == 17


async def test_a_lost_answer_to_a_post_may_have_been_applied() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(MetaAdsError) as lost:
        await _api(handler).set_status(TOKEN, "120000000000001", "PAUSED")

    assert lost.value.maybe_applied


async def test_a_request_that_never_connected_was_not_applied() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(MetaAdsError) as unreachable:
        await _api(handler).create_campaign(
            TOKEN, ACCOUNT, CampaignSpec(name="NRC-1 CAMPAIGN", objective="OUTCOME_ENGAGEMENT")
        )

    assert not unreachable.value.maybe_applied
    assert "graph.facebook.com" not in str(unreachable.value)


async def test_meta_unknown_error_on_a_post_may_have_been_applied() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "An unknown error", "code": 1}})

    with pytest.raises(MetaAdsError) as unknown:
        await _api(handler).set_budget(TOKEN, "120000000000002", BudgetType.DAILY, 3_000)

    assert unknown.value.maybe_applied


async def test_find_by_name_matches_the_name_exactly_on_our_side() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert json.loads(request.url.params["filtering"])[0]["value"] == "NRC-1 AD"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "120000000000009", "name": "NRC-1 AD (copy)"},
                    {"id": "120000000000004", "name": "NRC-1 AD"},
                ]
            },
        )

    assert await _api(handler).find_by_name(TOKEN, ACCOUNT, AdStep.AD, "NRC-1 AD") == (
        "120000000000004"
    )


# ---- Settings


async def test_ads_are_off_by_default_and_live_needs_the_app_secret() -> None:
    async with httpx.AsyncClient() as http:
        assert build_meta_ads_api(_settings(), http) is None
        assert build_meta_ads_api(_settings(ads_mode="live"), http) is None
        live = build_meta_ads_api(_settings(ads_mode="live", meta_app_secret=SECRET), http)
        simulated = build_meta_ads_api(_settings(app_env="local", ads_mode="simulator"), http)

    assert isinstance(live, HttpMetaAdsApi)
    assert isinstance(simulated, SimulatedMetaAds)
    assert simulated.simulated


def test_the_ads_simulator_is_refused_in_production() -> None:
    with pytest.raises(ValidationError, match="ADS_MODE=simulator"):
        _settings(app_env="production", ads_mode="simulator")


@pytest.mark.parametrize("app_env", ["local", "demo", "staging"])
def test_the_ads_simulator_is_allowed_outside_production(app_env: str) -> None:
    # Staging runs it for NRC-65's evidence (Prabhu, 10 Dec); every run is labelled simulated.
    assert _settings(app_env=app_env, ads_mode="simulator").ads_mode == "simulator"


def test_apply_hosts_are_split_lowercased_and_must_be_host_names() -> None:
    settings = _settings(ads_apply_hosts="Apply.NRC-Trials.org, join.nrc-trials.org")

    assert settings.ads_apply_hosts == ("apply.nrc-trials.org", "join.nrc-trials.org")
    with pytest.raises(ValidationError, match="ADS_APPLY_HOSTS"):
        _settings(ads_apply_hosts="https://apply.nrc-trials.org/path")


def test_audience_settings_default_to_adults_one_to_fifty_miles_and_no_interests() -> None:
    settings = _settings()

    assert (settings.ads_audience_min_age, settings.ads_audience_max_age) == (18, 65)
    assert (settings.ads_audience_min_radius_miles, settings.ads_audience_max_radius_miles) == (
        1,
        50,
    )
    assert settings.ads_interests_allowed is False
    assert settings.ads_interest_deny_terms == ()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ads_audience_min_age", 17),
        ("ads_audience_max_age", 66),
        ("ads_audience_min_radius_miles", 0),
        ("ads_audience_max_radius_miles", 51),
    ],
)
def test_an_audience_bound_cannot_leave_the_database_range(name: str, value: int) -> None:
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})


def test_the_audience_bounds_must_be_in_order() -> None:
    with pytest.raises(ValidationError, match="ADS_AUDIENCE_MIN_AGE must not exceed") as age:
        _settings(ads_audience_min_age=40, ads_audience_max_age=30)
    with pytest.raises(ValidationError, match="ADS_AUDIENCE_MIN_RADIUS_MILES must not exceed"):
        _settings(ads_audience_min_radius_miles=20, ads_audience_max_radius_miles=10)
    # A field check, not a model check: the error does not echo the other settings.
    assert REQUIRED["database_url"] not in str(age.value)
    # Equal bounds are allowed (one age, one radius).
    assert _settings(ads_audience_min_age=30, ads_audience_max_age=30).ads_audience_max_age == 30


def test_interest_deny_terms_are_split_lowercased_and_unique() -> None:
    settings = _settings(ads_interest_deny_terms=" Diabetes, Cancer ,HIV")

    assert settings.ads_interest_deny_terms == ("diabetes", "cancer", "hiv")
    # A fresh copy of .env.example has `ADS_INTEREST_DENY_TERMS=`.
    assert _settings(ads_interest_deny_terms="").ads_interest_deny_terms == ()
    with pytest.raises(ValidationError, match="ADS_INTEREST_DENY_TERMS lists a term twice"):
        _settings(ads_interest_deny_terms="Cancer,cancer")
    with pytest.raises(ValidationError, match="ADS_INTEREST_DENY_TERMS has a blank term"):
        _settings(ads_interest_deny_terms=("cancer", "  "))


@pytest.mark.parametrize("term", ["c++", "-cancer", "cancer!", "(hiv)"])
def test_a_deny_term_that_cannot_match_as_a_whole_word_is_refused_at_start_up(term: str) -> None:
    with pytest.raises(ValidationError, match="start and end with a letter or digit"):
        _settings(ads_interest_deny_terms=f"diabetes,{term}")


def test_a_deny_term_may_hold_spaces_and_symbols_inside() -> None:
    settings = _settings(ads_interest_deny_terms="type 2 diabetes,non-hodgkin")

    assert settings.ads_interest_deny_terms == ("type 2 diabetes", "non-hodgkin")


def test_the_daily_budget_bounds_must_be_in_order() -> None:
    with pytest.raises(ValidationError, match="ADS_MIN_DAILY_BUDGET"):
        _settings(ads_min_daily_budget=60_000, ads_max_daily_budget=50_000)
