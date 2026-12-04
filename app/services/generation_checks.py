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
from app.models.enums import FORMAT_SPECS, PostFormat
from app.models.studies import RECRUITMENT_OVER
from app.services import creatives
from app.services.eligibility import assert_generation_allowed

# Seam owned by Dinesh (NRC-7): assert_generation_allowed is the real gate now, so live mode may
# start once its own settings are complete.
VALIDATION_GATE_IS_STUB: Final = False

# Image text (F64) is rendered into the picture, so it needs its own validation PASS before any job.
# NRC-7 (Dinesh) adds that run kind (ValidationInputKind.IMAGE_TEXT, branch
# feature/NRC-7-suggestion-variants); until `assert_generation_allowed` requires it, admission
# refuses every draft that has image text. Firoz removes this when NRC-7's gate is merged: delete
# the constant and the check in jobs._check_request_fits, and drop the image_text_gate_built
# fixture in tests/test_pinned_models.py; keep the "refused while the gate is a stub" test as a
# skip naming this flag.
IMAGE_TEXT_GATE_IS_STUB: Final = True


@dataclass(frozen=True, slots=True)
class EligibleCreative:
    # The study snapshot the content was written against, recorded on the job.

    study_snapshot_id: UUID
    study_snapshot_version: int
    post_format: PostFormat


async def assert_generation_eligible(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, creative_version: int
) -> EligibleCreative:
    """Check every precondition for generating an image of this exact creative version.

    Raises:
        NotFoundError: no such creative visible to the caller (tenant and study access).
        VersionConflictError: creative_version is not the current one (details.current_version).
        GenerationNotEligibleError: details.reason names the failed check.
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
    if creative.language != latest.language:
        _not_eligible("LANGUAGE_NOT_ALLOWED")
    spec = FORMAT_SPECS.get(creative.post_format)
    if spec is None or spec.channel != creative.channel:
        _not_eligible("FORMAT_NOT_ALLOWED")
    await assert_generation_allowed(db, ctx.tenant_id, creative_id, creative_version)
    return EligibleCreative(
        creative.study_snapshot_id, creative.study_snapshot_version, creative.post_format
    )


def _not_eligible(reason: str) -> NoReturn:
    raise GenerationNotEligibleError(details={"reason": reason})
