"""Who an ad reaches: the seam NRC-53 (Firoz, audience rules) plugs into.

NRC-52 needs a site preset (a radius around a study site) and an age range. Until NRC-53 lands,
PresetAudiencePolicy checks them with fixed, conservative bounds and the presets from
ADS_SITE_PRESETS. NRC-53 replaces it with its own AudiencePolicy (presets checked against its
rules, refusals carrying the rule and evidence like NRC-19) without touching the ad run code:
build_audience_policy() is the one place to switch.

Nothing here reads or targets a personal attribute: only age and geography, which Meta's
personal attributes policy and the US rules for health ads allow.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Protocol
from uuid import UUID

from app.core.config import AdSitePreset, Settings
from app.core.errors import AdNotAllowedError

# Adults only until a study says otherwise (NRC-53). Meta's own range is 13..65, 65 meaning 65+.
MIN_AGE: Final = 18
MAX_AGE: Final = 65
# Meta's custom_locations radius is 0.63..50 miles; whole miles here.
MIN_RADIUS_MILES: Final = 1
MAX_RADIUS_MILES: Final = 50
AUDIENCE_NOT_ALLOWED: Final = "AUDIENCE_NOT_ALLOWED"


@dataclass(frozen=True, slots=True)
class AudienceRequest:
    site_key: str
    radius_miles: int
    age_min: int
    age_max: int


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


def _refuse(rule: str, message: str, **evidence: object) -> AdNotAllowedError:
    return AdNotAllowedError(
        message, details={"reason": AUDIENCE_NOT_ALLOWED, "rule": rule, "evidence": evidence}
    )


@dataclass(frozen=True, slots=True)
class PresetAudiencePolicy:
    """The interim policy: known site presets, adults, radius within Meta's bounds."""

    presets: Mapping[str, AdSitePreset]

    async def check(self, tenant_id: UUID, study_id: UUID, request: AudienceRequest) -> Audience:
        preset = self.presets.get(request.site_key)
        if preset is None:
            raise _refuse(
                "SITE_PRESET_UNKNOWN",
                "This site has no preset; ask an admin to add it.",
                site_key=request.site_key,
            )
        if not MIN_AGE <= request.age_min <= request.age_max <= MAX_AGE:
            raise _refuse(
                "AGE_RANGE",
                f"The age range must be within {MIN_AGE} to {MAX_AGE} (65 means 65 and over).",
                age_min=request.age_min,
                age_max=request.age_max,
            )
        if not MIN_RADIUS_MILES <= request.radius_miles <= MAX_RADIUS_MILES:
            raise _refuse(
                "RADIUS",
                f"The radius must be {MIN_RADIUS_MILES} to {MAX_RADIUS_MILES} miles.",
                radius_miles=request.radius_miles,
            )
        return Audience(
            site_key=request.site_key,
            site_label=preset.label,
            latitude=preset.latitude,
            longitude=preset.longitude,
            radius_miles=request.radius_miles,
            age_min=request.age_min,
            age_max=request.age_max,
        )


def build_audience_policy(settings: Settings) -> AudiencePolicy:
    # NRC-53 swaps this for its checked presets and audience rules.
    return PresetAudiencePolicy(dict(settings.ads_site_presets))
