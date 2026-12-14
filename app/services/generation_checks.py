# Whether a creative version may be sent for image generation (NRC-6/NRC-10 checks).
#
# Not named eligibility.py: NRC-7 (Dinesh) owns app.services.eligibility and its validation gate.

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, NoReturn
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import GenerationNotEligibleError, VersionConflictError
from app.models import StudySnapshot
from app.models.enums import MediaKind, PostFormat, format_spec
from app.models.studies import RECRUITMENT_OVER, STUDY_NOT_READY
from app.services import creatives
from app.services.eligibility import assert_generation_allowed

# Seam owned by Dinesh (NRC-7): assert_generation_allowed is the real gate now, so live mode may
# start once its own settings are complete.
VALIDATION_GATE_IS_STUB: Final = False


@dataclass(frozen=True, slots=True)
class EligibleCreative:
    # The study snapshot the content was written against, recorded on the job.

    study_snapshot_id: UUID
    study_snapshot_version: int
    post_format: PostFormat


async def assert_generation_eligible(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    creative_version: int,
    *,
    needs_image_text: bool = True,
) -> EligibleCreative:
    """Check every precondition for generating an image of this exact creative version.

    Raises:
        NotFoundError: no such creative visible to the caller (tenant and study access).
        VersionConflictError: creative_version is not the current one (details.current_version).
        GenerationNotEligibleError: details.reason names the failed check; STUDY_NOT_READY
            also lists details.missing (approved_claims, required_disclosures). A video format is
            VIDEO_FORMAT_NOT_GENERATED.
        ValidationNotPassedError: the brief of this version has not passed validation.
    """
    creative = await creatives.get_creative(db, ctx, creative_id)
    if creative.version != creative_version:
        raise VersionConflictError(details={"current_version": creative.version})

    # The latest snapshot decides: a study closed, or whose approved end date passed, after the
    # draft was written is not eligible.
    latest = (
        await db.scalars(
            select(StudySnapshot)
            .where(
                StudySnapshot.tenant_id == ctx.tenant_id,
                StudySnapshot.study_id == creative.study_id,
            )
            .order_by(StudySnapshot.version.desc())
            .limit(1)
        )
    ).one()
    if latest.recruitment_phase(datetime.now(UTC)) in RECRUITMENT_OVER:
        _not_eligible("STUDY_CLOSED")
    # An internal draft study (no approved claims or required disclosures yet) never generates.
    if missing := latest.missing_wording():
        _not_eligible(STUDY_NOT_READY, missing=[wording.value for wording in missing])
    if creative.language != latest.language:
        _not_eligible("LANGUAGE_NOT_ALLOWED")
    spec = format_spec(creative.channel, creative.post_format)
    if spec is None:
        _not_eligible("FORMAT_NOT_ALLOWED")
    if spec.media_kind is MediaKind.VIDEO:
        # A video format takes an uploaded video (NRC-3); no image is generated for it.
        _not_eligible("VIDEO_FORMAT_NOT_GENERATED")
    await assert_generation_allowed(
        db, ctx.tenant_id, creative_id, creative_version, needs_image_text=needs_image_text
    )
    return EligibleCreative(
        creative.study_snapshot_id, creative.study_snapshot_version, creative.post_format
    )


def _not_eligible(reason: str, **details: object) -> NoReturn:
    raise GenerationNotEligibleError(details={"reason": reason, **details})
