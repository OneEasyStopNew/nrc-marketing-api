"""Who an ad reaches: NRC-52's seam, and the audience rules of NRC-53 behind it.

An ad targets a radius around a site preset and an age range, nothing else. The age range must sit
inside the study's approved range (cut to the ages NRC may target); interests are refused unless
a deny list is agreed and the switch is opened; every refusal carries details.rule and
details.evidence like NRC-19. The ad run code only sees AudiencePolicy: build_audience_policy() is
the one place that picks the implementation.

Nothing here reads or targets a personal attribute: only age and geography, which Meta's
personal attributes policy and the US rules for health ads allow.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from typing import Final, Protocol
from uuid import UUID

from app.core.config import AdSitePreset, Settings
from app.core.errors import AdNotAllowedError
from app.models.enums import AdRefusalReason, AudienceRule

# One message per rule, filled from the rule's evidence. Every AudienceRule has one (tested).
_MESSAGES: Final[Mapping[AudienceRule, str]] = {
    AudienceRule.SITE_PRESET_UNKNOWN: "This site has no preset; ask an admin to add it.",
    AudienceRule.SITE_NOT_IN_STUDY: "This site is not one of the study's sites.",
    AudienceRule.RADIUS: "The radius must be {min} to {max} miles.",
    AudienceRule.AGE_RANGE: (
        "The age range must be within {meta_min} to {meta_max} (65 means 65 and over)."
    ),
    AudienceRule.STUDY_AGE_RANGE_MISSING: (
        "The study has no approved age range, so no age can be targeted."
    ),
    AudienceRule.AGE_RANGE_EMPTY: (
        "The study's age range has no age that ads may target ({meta_min} to {meta_max})."
    ),
    AudienceRule.AGE_OUTSIDE_STUDY: (
        "The ages must be within the study's range: {allowed_min} to {allowed_max}."
    ),
    AudienceRule.AUDIENCE_INTERESTS_NOT_ALLOWED: "Ads cannot target interests.",
    AudienceRule.AUDIENCE_INTEREST_DENIED: "This interest cannot be targeted.",
}


@dataclass(frozen=True, slots=True)
class AudienceRequest:
    site_key: str
    radius_miles: int
    age_min: int
    age_max: int
    # What the study's approved facts say; None or empty when the facts lack it (refused).
    study_min_age: int | None = None
    study_max_age: int | None = None
    study_sites: tuple[str, ...] = ()
    study_snapshot_id: UUID | None = None
    # Not part of the API request: no route can set it, so the default path is always closed.
    interests: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Audience:
    """A checked audience, exactly what the ad set will target."""

    site_key: str
    site_label: str
    latitude: Decimal
    longitude: Decimal
    radius_miles: int
    age_min: int
    age_max: int


class AudiencePolicy(Protocol):
    async def check(self, tenant_id: UUID, study_id: UUID, request: AudienceRequest) -> Audience:
        """Return the audience to target, or refuse.

        Raises:
            AdNotAllowedError: details.reason AUDIENCE_NOT_ALLOWED, details.rule and
                details.evidence.
        """
        ...


def study_audience_facts(
    facts: Mapping[str, object],
) -> tuple[int | None, int | None, tuple[str, ...]]:
    """The age range and site names of a snapshot's facts; anything malformed counts as missing."""

    def age(key: str) -> int | None:
        value = facts.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    sites = facts.get("sites")
    names = tuple(s for s in sites if isinstance(s, str)) if isinstance(sites, list) else ()
    return age("min_age"), age("max_age"), names


def _normal(name: str) -> str:
    return " ".join(name.split()).casefold()


def _refuse(rule: AudienceRule, **evidence: object) -> AdNotAllowedError:
    return AdNotAllowedError(
        _MESSAGES[rule].format(**evidence),
        details={
            "reason": AdRefusalReason.AUDIENCE_NOT_ALLOWED,
            "rule": rule,
            "evidence": evidence,
        },
    )


@dataclass(frozen=True, slots=True)
class StudyAudiencePolicy:
    """Known site presets of the study, adult ages inside the study's range, bounded radius."""

    presets: Mapping[str, AdSitePreset]
    min_age: int
    max_age: int
    min_radius_miles: int
    max_radius_miles: int
    interests_allowed: bool
    # (term, whole-word pattern), compiled once.
    deny_terms: tuple[tuple[str, re.Pattern[str]], ...]

    async def check(self, tenant_id: UUID, study_id: UUID, request: AudienceRequest) -> Audience:
        preset = self._site(request)
        self._radius(request)
        self._ages(study_id, request)
        self._interests(request)
        return Audience(
            site_key=request.site_key,
            site_label=preset.label,
            latitude=preset.latitude,
            longitude=preset.longitude,
            radius_miles=request.radius_miles,
            age_min=request.age_min,
            age_max=request.age_max,
        )

    def _site(self, request: AudienceRequest) -> AdSitePreset:
        preset = self.presets.get(request.site_key)
        if preset is None:
            raise _refuse(
                AudienceRule.SITE_PRESET_UNKNOWN,
                site_key=request.site_key,
                known_site_keys=sorted(self.presets),
            )
        if _normal(preset.label) not in {_normal(name) for name in request.study_sites}:
            raise _refuse(
                AudienceRule.SITE_NOT_IN_STUDY,
                site_key=request.site_key,
                site_label=preset.label,
                study_sites=list(request.study_sites),
            )
        return preset

    def _radius(self, request: AudienceRequest) -> None:
        if not self.min_radius_miles <= request.radius_miles <= self.max_radius_miles:
            raise _refuse(
                AudienceRule.RADIUS,
                radius_miles=request.radius_miles,
                min=self.min_radius_miles,
                max=self.max_radius_miles,
            )

    def _ages(self, study_id: UUID, request: AudienceRequest) -> None:
        if not self.min_age <= request.age_min <= request.age_max <= self.max_age:
            raise _refuse(
                AudienceRule.AGE_RANGE,
                age_min=request.age_min,
                age_max=request.age_max,
                meta_min=self.min_age,
                meta_max=self.max_age,
            )
        study_min, study_max = request.study_min_age, request.study_max_age
        if study_min is None or study_max is None:
            raise _refuse(
                AudienceRule.STUDY_AGE_RANGE_MISSING,
                study_id=str(study_id),
                snapshot_id=None
                if request.study_snapshot_id is None
                else str(request.study_snapshot_id),
            )
        # A study can reach beyond what Meta targets (max 75, Meta stops at 65+): the limit is the
        # overlap. The request must sit inside it; it is refused, never narrowed, so the stored
        # run and the Meta ad set are what the user asked for and saw.
        allowed_min = max(study_min, self.min_age)
        allowed_max = min(study_max, self.max_age)
        study_evidence = {
            "age_min": request.age_min,
            "age_max": request.age_max,
            "study_min_age": study_min,
            "study_max_age": study_max,
            "allowed_min": allowed_min,
            "allowed_max": allowed_max,
            "meta_min": self.min_age,
            "meta_max": self.max_age,
        }
        if allowed_min > allowed_max:
            raise _refuse(AudienceRule.AGE_RANGE_EMPTY, **study_evidence)
        if request.age_min < allowed_min or request.age_max > allowed_max:
            raise _refuse(AudienceRule.AGE_OUTSIDE_STUDY, **study_evidence)

    def _interests(self, request: AudienceRequest) -> None:
        if not request.interests:
            return
        if not self.interests_allowed:
            # The count only: an interest can name a condition.
            raise _refuse(
                AudienceRule.AUDIENCE_INTERESTS_NOT_ALLOWED, interest_count=len(request.interests)
            )
        for interest in request.interests:
            for term, pattern in self.deny_terms:
                if pattern.search(interest):
                    raise _refuse(
                        AudienceRule.AUDIENCE_INTEREST_DENIED, interest=interest, matched_term=term
                    )


@lru_cache(maxsize=8)
def _deny_patterns(terms: tuple[str, ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    # The policy is built per request; the terms only change with the settings.
    return tuple((term, re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)) for term in terms)


def build_audience_policy(settings: Settings) -> AudiencePolicy:
    return StudyAudiencePolicy(
        presets=dict(settings.ads_site_presets),
        min_age=settings.ads_audience_min_age,
        max_age=settings.ads_audience_max_age,
        min_radius_miles=settings.ads_audience_min_radius_miles,
        max_radius_miles=settings.ads_audience_max_radius_miles,
        interests_allowed=settings.ads_interests_allowed,
        deny_terms=_deny_patterns(settings.ads_interest_deny_terms),
    )
