"""Generation eligibility: may image generation start for this creative version?

Two entry points share one validation rule:

- check_generation_eligibility answers the UI, so the Generate button can say why it is disabled.
- assert_generation_allowed is the gate job admission runs (app.services.generation_checks); it
  raises ValidationNotPassedError instead of answering.
- assert_video_validated is the publish gate of a video version's video (NRC-9), with the same
  error and reasons for that one video.

The latest stored brief validation of the version decides, and so does the latest stored image text
validation when the version has image text. A run checked against an older policy version no
longer counts, so a new policy makes every brief and image text validate again.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, ValidationNotPassedError
from app.models import Creative, CreativeVersion, StudySnapshot
from app.models.enums import ValidationInputKind
from app.models.studies import RECRUITMENT_OVER
from app.schemas.policies import EligibilityReason, GenerationEligibility, PolicySummary
from app.schemas.validations import Outcome
from app.services import policies, validations
from app.services.creatives import visible_to
from app.services.validations import AssetPin

REASON_MESSAGES: Final[Mapping[EligibilityReason, str]] = MappingProxyType(
    {
        EligibilityReason.ELIGIBLE: "The brief passed validation (active policy).",
        EligibilityReason.STALE_VERSION: "A newer version of this creative exists. Reload it.",
        EligibilityReason.STUDY_CLOSED: "The study is closed to recruitment.",
        EligibilityReason.STUDY_NOT_READY: "The study has no approved claims or required "
        "disclosures yet, so it is an internal draft.",
        EligibilityReason.NO_ACTIVE_POLICY: "This tenant has no active policy to validate against.",
        EligibilityReason.NOT_VALIDATED: "Validate the brief for this version before generating.",
        EligibilityReason.VALIDATION_FAILED: "The brief failed validation. Fix and revalidate.",
        EligibilityReason.NEEDS_REVIEW: "The brief needs a human decision before generating.",
    }
)
# Said instead of the ELIGIBLE message when the version has image text that passed as well.
ELIGIBLE_WITH_IMAGE_TEXT_MESSAGE: Final = (
    "The brief and image text passed validation (active policy)."
)
# The same reasons when it is the image text that blocks (the brief itself passed).
IMAGE_TEXT_MESSAGES: Final[Mapping[EligibilityReason, str]] = MappingProxyType(
    {
        EligibilityReason.NOT_VALIDATED: "Validate the image text before generating.",
        EligibilityReason.VALIDATION_FAILED: "Image text failed validation. Fix and revalidate.",
        EligibilityReason.NEEDS_REVIEW: "The image text needs a human decision before generating.",
    }
)
# The same reasons when it is the video of a video creative that blocks publishing (NRC-9).
VIDEO_MESSAGES: Final[Mapping[EligibilityReason, str]] = MappingProxyType(
    {
        EligibilityReason.NO_ACTIVE_POLICY: "This tenant has no active policy to validate against.",
        EligibilityReason.NOT_VALIDATED: "Validate this video under the active policy.",
        EligibilityReason.VALIDATION_FAILED: "The video failed validation. Fix and revalidate.",
        EligibilityReason.NEEDS_REVIEW: "The video's validation needs review; only a pass "
        "publishes.",
    }
)
_REASON_BY_OUTCOME: Final[Mapping[Outcome, EligibilityReason]] = MappingProxyType(
    {
        Outcome.PASS: EligibilityReason.ELIGIBLE,
        Outcome.FAIL: EligibilityReason.VALIDATION_FAILED,
        Outcome.NEEDS_REVIEW: EligibilityReason.NEEDS_REVIEW,
    }
)


@dataclass(frozen=True, slots=True)
class _ValidationStatus:
    # reason is ELIGIBLE only for a PASS against the active policy version.
    reason: EligibilityReason
    policy_bundle_version: int | None
    # The latest finished run of input_kind for the version, whatever its outcome; None when none.
    latest_run_id: UUID | None
    # Which input decided: the brief, or the image text when the brief passed and the text didn't.
    input_kind: ValidationInputKind
    # True when the version has image text and it passed too (only read for ELIGIBLE).
    image_text_passed: bool = False


async def check_generation_eligibility(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    creative_version: int | None = None,
) -> GenerationEligibility:
    """Decide whether generation may start for one creative version (default: the current one).

    Raises:
        NotFoundError: no such creative visible to the caller, or no such version yet.
    """
    creative = (
        await db.execute(
            select(Creative.current_version, Creative.study_id).where(
                *visible_to(ctx), Creative.id == creative_id
            )
        )
    ).one_or_none()
    if creative is None:
        raise NotFoundError("Creative not found.")

    version = creative.current_version if creative_version is None else creative_version
    if version > creative.current_version:
        raise NotFoundError("Creative version not found.")
    status = await _validation_status(db, ctx.tenant_id, creative_id, version)
    blocking = await _blocking_reason(db, ctx, creative.study_id, version, creative.current_version)
    reason = status.reason if blocking is None else blocking
    eligible = reason is EligibilityReason.ELIGIBLE

    return GenerationEligibility(
        creative_id=creative_id,
        creative_version=version,
        eligible=eligible,
        reason=reason,
        message=REASON_MESSAGES[reason] if blocking else _message(status),
        policy_bundle_version=status.policy_bundle_version,
        # Reported only when it is what makes the version eligible: the brief's run; the image
        # text's own run is not reported (the response has no field for it).
        validation_run_id=status.latest_run_id if eligible else None,
    )


async def assert_generation_allowed(
    session: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    creative_version: int,
    *,
    needs_image_text: bool = True,
) -> None:
    """The validation-PASS gate for generating this exact creative version.

    The caller (app.services.generation_checks) has already checked that the creative is visible,
    current and in a recruiting study. needs_image_text is False for a video clip, which shows no
    image text, so a draft's text result never blocks it.

    Raises:
        ValidationNotPassedError: details.validation_run_id is the latest run of the input that
            blocks (the brief; or the image text when the brief passed, then details.input_kind is
            "image_text") for the version (None when there is none) and details.status the
            EligibilityReason: NOT_VALIDATED, VALIDATION_FAILED, NEEDS_REVIEW or NO_ACTIVE_POLICY.
    """
    status = await _validation_status(
        session, tenant_id, creative_id, creative_version, needs_image_text=needs_image_text
    )
    if status.reason is EligibilityReason.ELIGIBLE:
        return
    run_id = None if status.latest_run_id is None else str(status.latest_run_id)
    details = {"validation_run_id": run_id, "status": status.reason.value}
    if status.input_kind is ValidationInputKind.IMAGE_TEXT:
        # Added only when the image text blocks, so a brief block keeps its published details.
        details["input_kind"] = status.input_kind.value
    raise ValidationNotPassedError(_message(status), details=details)


async def assert_video_validated(
    session: AsyncSession, tenant_id: UUID, creative_id: UUID, creative_version: int, pin: AssetPin
) -> None:
    """The publish gate of a video creative version (NRC-9): its video's latest finished video
    validation, of exactly this asset, stored version and bytes, passed under the active policy.

    Raises:
        ValidationNotPassedError: details.input_kind is "video", details.validation_run_id the
            latest such run (None when there is none) and details.status the EligibilityReason:
            NOT_VALIDATED, VALIDATION_FAILED, NEEDS_REVIEW or NO_ACTIVE_POLICY.
    """
    policy = await policies.get_active_policy_summary(session, tenant_id)
    latest = await validations.latest_image_outcome(
        session, tenant_id, creative_id, creative_version, pin, ValidationInputKind.VIDEO
    )
    if policy is None:
        reason = EligibilityReason.NO_ACTIVE_POLICY
    elif latest is None or latest.policy_bundle_version != policy.version:
        reason = EligibilityReason.NOT_VALIDATED
    else:
        reason = _REASON_BY_OUTCOME[latest.outcome]
    if reason is EligibilityReason.ELIGIBLE:
        return
    details = {
        "validation_run_id": None if latest is None else str(latest.validation_run_id),
        "status": reason.value,
        "input_kind": ValidationInputKind.VIDEO.value,
    }
    raise ValidationNotPassedError(VIDEO_MESSAGES[reason], details=details)


async def _blocking_reason(
    db: AsyncSession, ctx: TenantContext, study_id: UUID, version: int, current_version: int
) -> EligibilityReason | None:
    if version != current_version:
        return EligibilityReason.STALE_VERSION
    latest = await db.scalar(
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    # Closed explicitly, or the approved end date has passed.
    if latest is None or latest.recruitment_phase(datetime.now(UTC)) in RECRUITMENT_OVER:
        return EligibilityReason.STUDY_CLOSED
    if latest.missing_wording():
        return EligibilityReason.STUDY_NOT_READY
    return None


async def _validation_status(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    version: int,
    *,
    needs_image_text: bool = True,
) -> _ValidationStatus:
    policy = await policies.get_active_policy_summary(db, tenant_id)
    brief = await _kind_status(
        db, tenant_id, creative_id, version, policy, ValidationInputKind.BRIEF
    )
    if brief.reason is not EligibilityReason.ELIGIBLE or not needs_image_text:
        return brief
    # Image text is rendered into the picture, so a version that has any needs its own PASS too.
    has_image_text = await db.scalar(
        select(CreativeVersion.image_text.is_not(None)).where(
            CreativeVersion.tenant_id == tenant_id,
            CreativeVersion.creative_id == creative_id,
            CreativeVersion.version == version,
        )
    )
    if not has_image_text:
        return brief
    image_text = await _kind_status(
        db, tenant_id, creative_id, version, policy, ValidationInputKind.IMAGE_TEXT
    )
    if image_text.reason is EligibilityReason.ELIGIBLE:
        return replace(brief, image_text_passed=True)
    return image_text


async def _kind_status(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    version: int,
    policy: PolicySummary | None,
    input_kind: ValidationInputKind,
) -> _ValidationStatus:
    latest = await validations.latest_outcome(db, tenant_id, creative_id, version, input_kind)
    latest_run_id = None if latest is None else latest.validation_run_id
    if policy is None:
        return _ValidationStatus(
            EligibilityReason.NO_ACTIVE_POLICY, None, latest_run_id, input_kind
        )
    if latest is None or latest.policy_bundle_version != policy.version:
        return _ValidationStatus(
            EligibilityReason.NOT_VALIDATED, policy.version, latest_run_id, input_kind
        )
    return _ValidationStatus(
        _REASON_BY_OUTCOME[latest.outcome], policy.version, latest_run_id, input_kind
    )


def _message(status: _ValidationStatus) -> str:
    if status.input_kind is ValidationInputKind.IMAGE_TEXT:
        # A reason the image text table does not cover (never returned today) reads as the brief's.
        return IMAGE_TEXT_MESSAGES.get(status.reason) or REASON_MESSAGES[status.reason]
    if status.reason is EligibilityReason.ELIGIBLE and status.image_text_passed:
        return ELIGIBLE_WITH_IMAGE_TEXT_MESSAGE
    return REASON_MESSAGES[status.reason]
