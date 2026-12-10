"""NRC-53 audience rules, through build_audience_policy (the path the API uses)."""

import re
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import AdSitePreset, Settings
from app.core.errors import AdNotAllowedError
from app.models.enums import AdRefusalReason, AudienceRule
from app.services.ad_audience import (
    _MESSAGES,
    Audience,
    AudiencePolicy,
    AudienceRequest,
    build_audience_policy,
)

# The settings every test needs (as in tests/test_config.py; test modules do not import each other).
REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
SITE = AdSitePreset(
    label="Doral Site", latitude=Decimal("25.819500"), longitude=Decimal("-80.355300")
)
TENANT = uuid4()
STUDY = uuid4()
SNAPSHOT = uuid4()


def _policy(**overrides: Any) -> AudiencePolicy:
    settings = Settings(
        _env_file=None, **{**REQUIRED, "ads_site_presets": {"doral": SITE}, **overrides}
    )
    return build_audience_policy(settings)


def _request(**overrides: Any) -> AudienceRequest:
    base = AudienceRequest(
        site_key="doral",
        radius_miles=15,
        age_min=40,
        age_max=64,
        study_min_age=18,
        study_max_age=75,
        study_sites=("Doral Site",),
        study_snapshot_id=SNAPSHOT,
    )
    return replace(base, **overrides)


async def _refusal(request: AudienceRequest, rule: AudienceRule, **settings: Any) -> dict[str, Any]:
    """Refused with this rule: the message is the rule's own, the reason is the audience one.

    Returns the evidence.
    """
    # The message up to its first placeholder is the part that names the rule.
    start = re.escape(_MESSAGES[rule].split("{")[0])
    with pytest.raises(AdNotAllowedError, match=f"^{start}") as refused:
        await _policy(**settings).check(TENANT, STUDY, request)
    details = refused.value.details
    assert details is not None
    assert details["reason"] == AdRefusalReason.AUDIENCE_NOT_ALLOWED
    assert details["rule"] == rule
    evidence = details["evidence"]
    assert isinstance(evidence, dict)
    return evidence


async def _passes(request: AudienceRequest, **settings: Any) -> Audience:
    return await _policy(**settings).check(TENANT, STUDY, request)


# ---- The normal case


async def test_an_allowed_request_returns_exactly_what_the_ad_set_will_target() -> None:
    audience = await _passes(_request())

    assert audience == Audience(
        site_key="doral",
        site_label="Doral Site",
        latitude=Decimal("25.819500"),
        longitude=Decimal("-80.355300"),
        radius_miles=15,
        age_min=40,
        age_max=64,
    )


# ---- Ages: Meta and NRC bounds, then the study's range


@pytest.mark.parametrize(("age_min", "age_max"), [(17, 40), (40, 66), (50, 40)])
async def test_ages_outside_the_adult_range_or_out_of_order_are_refused(
    age_min: int, age_max: int
) -> None:
    evidence = await _refusal(_request(age_min=age_min, age_max=age_max), AudienceRule.AGE_RANGE)

    assert evidence == {"age_min": age_min, "age_max": age_max, "meta_min": 18, "meta_max": 65}


@pytest.mark.parametrize(("age_min", "age_max"), [(18, 18), (18, 64), (64, 64)])
async def test_the_edges_of_the_adult_range_pass(age_min: int, age_max: int) -> None:
    audience = await _passes(_request(age_min=age_min, age_max=age_max))

    assert (audience.age_min, audience.age_max) == (age_min, age_max)


async def test_a_narrower_age_bound_setting_applies() -> None:
    request = _request(age_min=21, age_max=60)

    evidence = await _refusal(request, AudienceRule.AGE_RANGE, ads_audience_min_age=25)

    assert evidence["meta_min"] == 25


async def test_a_request_wider_than_the_study_range_is_refused_with_both_ranges() -> None:
    request = _request(age_min=18, age_max=65, study_min_age=30, study_max_age=50)

    evidence = await _refusal(request, AudienceRule.AGE_OUTSIDE_STUDY)

    assert evidence == {
        "age_min": 18,
        "age_max": 65,
        "study_min_age": 30,
        "study_max_age": 50,
        "allowed_min": 30,
        "allowed_max": 50,
        "meta_min": 18,
        "meta_max": 65,
    }


@pytest.mark.parametrize(("age_min", "age_max"), [(29, 50), (30, 51)])
async def test_one_year_outside_the_study_range_is_refused_on_either_side(
    age_min: int, age_max: int
) -> None:
    request = _request(age_min=age_min, age_max=age_max, study_min_age=30, study_max_age=50)

    await _refusal(request, AudienceRule.AGE_OUTSIDE_STUDY)


async def test_exactly_the_study_range_passes() -> None:
    audience = await _passes(_request(age_min=30, age_max=50, study_min_age=30, study_max_age=50))

    assert (audience.age_min, audience.age_max) == (30, 50)


# api#109: Meta reads 65 as "65 and over", so an ad that sends 65 reaches people above the study's
# top age. A study always states both ages, so no study is open-ended: 64 is the highest age sent.
@pytest.mark.parametrize(
    ("study_min", "study_max", "allowed_min", "allowed_max"),
    [(18, 65, 18, 64), (40, 70, 40, 64), (18, 75, 18, 64), (30, 64, 30, 64), (30, 63, 30, 63)],
    ids=["18-65", "40-70", "18-75", "top is 64", "top is 63"],
)
async def test_a_study_range_at_or_above_65_stops_at_64_and_the_request_is_not_narrowed(
    study_min: int, study_max: int, allowed_min: int, allowed_max: int
) -> None:
    study = {"study_min_age": study_min, "study_max_age": study_max}

    # The widest request that fits is accepted exactly as sent.
    widest = await _passes(_request(age_min=allowed_min, age_max=allowed_max, **study))
    assert (widest.age_min, widest.age_max) == (allowed_min, allowed_max)

    # 65 is refused whatever the study says, and the evidence names the limit that applies.
    request = _request(age_min=allowed_min, age_max=65, **study)
    evidence = await _refusal(request, AudienceRule.AGE_OUTSIDE_STUDY)
    assert (evidence["allowed_min"], evidence["allowed_max"]) == (allowed_min, allowed_max)
    assert (evidence["study_min_age"], evidence["study_max_age"]) == (study_min, study_max)
    assert evidence["meta_max"] == 65


@pytest.mark.parametrize(
    ("study_min", "study_max"),
    [(10, 17), (66, 80), (65, 80), (50, 30)],
    ids=["below 18", "above 65", "starts at 65", "inverted"],
)
async def test_a_study_range_with_no_targetable_age_is_refused(
    study_min: int, study_max: int
) -> None:
    request = _request(study_min_age=study_min, study_max_age=study_max)

    evidence = await _refusal(request, AudienceRule.AGE_RANGE_EMPTY)

    assert (evidence["study_min_age"], evidence["study_max_age"]) == (study_min, study_max)


@pytest.mark.parametrize(
    ("study_min", "study_max"), [(None, 75), (18, None), (None, None)], ids=["min", "max", "both"]
)
async def test_a_study_without_an_approved_age_range_is_refused_not_defaulted(
    study_min: int | None, study_max: int | None
) -> None:
    request = _request(study_min_age=study_min, study_max_age=study_max)

    evidence = await _refusal(request, AudienceRule.STUDY_AGE_RANGE_MISSING)

    assert evidence == {"study_id": str(STUDY), "snapshot_id": str(SNAPSHOT)}


# ---- Radius


@pytest.mark.parametrize("radius", [0, 51, -1])
async def test_a_radius_outside_one_to_fifty_miles_is_refused(radius: int) -> None:
    evidence = await _refusal(_request(radius_miles=radius), AudienceRule.RADIUS)

    assert evidence == {"radius_miles": radius, "min": 1, "max": 50}


@pytest.mark.parametrize("radius", [1, 50])
async def test_the_radius_limits_themselves_pass(radius: int) -> None:
    assert (await _passes(_request(radius_miles=radius))).radius_miles == radius


async def test_a_smaller_radius_setting_applies() -> None:
    evidence = await _refusal(
        _request(radius_miles=30), AudienceRule.RADIUS, ads_audience_max_radius_miles=25
    )

    assert evidence == {"radius_miles": 30, "min": 1, "max": 25}


# ---- Sites


async def test_an_unknown_site_is_refused_and_only_site_keys_are_listed() -> None:
    evidence = await _refusal(_request(site_key="tamarac"), AudienceRule.SITE_PRESET_UNKNOWN)

    assert evidence == {"site_key": "tamarac", "known_site_keys": ["doral"]}


async def test_no_preset_at_all_means_no_site_can_be_targeted() -> None:
    evidence = await _refusal(_request(), AudienceRule.SITE_PRESET_UNKNOWN, ads_site_presets={})

    assert evidence["known_site_keys"] == []


@pytest.mark.parametrize("study_sites", [(), ("Miami Bird Rd",), ("Doral",)])
async def test_a_site_that_is_not_one_of_the_studys_sites_is_refused(
    study_sites: tuple[str, ...],
) -> None:
    evidence = await _refusal(_request(study_sites=study_sites), AudienceRule.SITE_NOT_IN_STUDY)

    assert evidence == {
        "site_key": "doral",
        "site_label": "Doral Site",
        "study_sites": list(study_sites),
    }


async def test_the_site_match_ignores_case_and_spacing_and_any_of_several_sites_counts() -> None:
    sites = ("Miami Bird Rd", "  doral   SITE ")

    assert (await _passes(_request(study_sites=sites))).site_label == "Doral Site"


# ---- Interests


async def test_any_interest_is_refused_by_default_and_the_term_is_not_echoed() -> None:
    request = _request(interests=("diabetes support",))

    evidence = await _refusal(request, AudienceRule.AUDIENCE_INTERESTS_NOT_ALLOWED)

    assert evidence == {"interest_count": 1}


async def test_a_deny_list_alone_does_not_open_interests() -> None:
    await _refusal(
        _request(interests=("gardening",)),
        AudienceRule.AUDIENCE_INTERESTS_NOT_ALLOWED,
        ads_interest_deny_terms="cancer",
    )


async def test_an_interest_that_matches_no_deny_term_passes_when_interests_are_open() -> None:
    audience = await _passes(
        _request(interests=("gardening", "cooking")),
        ads_interests_allowed=True,
        ads_interest_deny_terms="diabetes,cancer",
    )

    assert audience.site_key == "doral"


@pytest.mark.parametrize(
    ("interests", "interest", "term"),
    [
        (("Diabetes support groups", "gardening"), "Diabetes support groups", "diabetes"),
        (("gardening", "Cancer survivors"), "Cancer survivors", "cancer"),
        (("gardening", "type 2 DIABETES"), "type 2 DIABETES", "diabetes"),
    ],
    ids=["first interest", "second interest, second term", "other case"],
)
async def test_a_deny_term_refuses_the_interest_that_holds_it_as_a_whole_word(
    interests: tuple[str, ...], interest: str, term: str
) -> None:
    evidence = await _refusal(
        _request(interests=interests),
        AudienceRule.AUDIENCE_INTEREST_DENIED,
        ads_interests_allowed=True,
        ads_interest_deny_terms="diabetes,cancer",
    )

    assert evidence == {"interest": interest, "matched_term": term}


async def test_a_deny_term_inside_a_longer_word_does_not_match() -> None:
    audience = await _passes(
        _request(interests=("prediabetes", "cancerous growth")),
        ads_interests_allowed=True,
        ads_interest_deny_terms="diabetes,cancer",
    )

    assert audience.site_key == "doral"


# ---- Order and bookkeeping


async def test_the_site_is_checked_before_the_radius_and_the_ages() -> None:
    request = _request(site_key="tamarac", radius_miles=99, age_min=1, age_max=2)

    await _refusal(request, AudienceRule.SITE_PRESET_UNKNOWN)


@pytest.mark.parametrize("rule", list(AudienceRule))
def test_every_audience_rule_has_a_message(rule: AudienceRule) -> None:
    assert _MESSAGES[rule].strip()


def test_every_audience_message_can_be_filled_from_its_evidence() -> None:
    evidence = {
        "min": 1,
        "max": 50,
        "meta_min": 18,
        "meta_max": 65,
        "allowed_min": 30,
        "allowed_max": 50,
    }

    for message in _MESSAGES.values():
        assert message.format(**evidence)
