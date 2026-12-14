# Validation endpoints.
# Briefs and captions are validated for real (app.services.validations). Image validation
# answers from the demo stubs when DEMO_STUBS=true, else 501 (or a real job once its mode is on).
# Video has no stub: with or without DEMO_STUBS it follows VIDEO_VALIDATION_MODE (501 when off).

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Response, status

from app.api.deps import (
    CreativeReader,
    DbSession,
    DemoStubsDep,
    IdempotencyKey,
    SettingsDep,
    ValidationRunner,
)
from app.core.errors import NotFoundError
from app.schemas.common import ErrorBody
from app.schemas.policy_evidence import ValidationContextRead
from app.schemas.validations import (
    TextSetAccepted,
    TextSetCreate,
    TextSetRead,
    ValidationAccepted,
    ValidationCreate,
    ValidationInputKind,
    ValidationRunRead,
)
from app.services import policy_evidence, text_sets, validations

router = APIRouter()

_NOT_YET: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody, "description": "Not found, or not visible to the caller."},
    501: {"model": ErrorBody, "description": "Not implemented yet (DEMO_STUBS is off)."},
}
_VALIDATIONS: dict[int | str, dict[str, Any]] = {
    **_NOT_YET,
    409: {
        "model": ErrorBody,
        "description": "NO_ACTIVE_POLICY, or Idempotency-Key reused with a different body.",
    },
    429: {
        "model": ErrorBody,
        "description": "VALIDATION_LIMIT_REACHED: too many validations queued or running for the "
        "tenant; retry later. VALIDATION_DAILY_BUDGET_REACHED: the tenant's validation spend in "
        "the last 24 hours, plus the worst case of its queued jobs, would pass the daily budget; "
        "retry once older spend leaves the window.",
    },
}
# POST /validations also answers for images and videos.
_VALIDATION_CREATE: dict[int | str, dict[str, Any]] = {
    **_VALIDATIONS,
    422: {
        "model": ErrorBody,
        "description": "Invalid fields (see details.fields), or UNSUPPORTED_MEDIA: the video "
        "no longer meets the current limits (details.reason is the upload reason code, e.g. "
        "VIDEO_TOO_LONG or VIDEO_UNSUPPORTED_CODEC).",
    },
    501: {
        "model": ErrorBody,
        "description": "Not implemented yet: DEMO_STUBS is off, or image or video validation is "
        "switched off for the environment.",
    },
}


@router.post(
    "/validations",
    tags=["validations"],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Validate a brief, caption, image text, image or video",
    description="Briefs, captions and image text (input_kind image_text, the words inside the "
    "image) are queued as a job (state QUEUED) and checked against the "
    "active policy and the study facts by the worker: poll GET /validations/{validation_run_id} "
    "until SUCCEEDED (or FAILED). Semantic rules need the model check (VALIDATION_MODEL_MODE); "
    "without it they stay UNABLE_TO_ASSESS. A finished PASS or FAIL with identical content, "
    "configuration and versions is reused (state SUCCEEDED), and so is a NEEDS_REVIEW with no "
    "rule UNABLE_TO_ASSESS and no coverage gap (e.g. only an optional rule failed). "
    "job_id equals validation_run_id. An equal request for the same creative version made "
    "while its run is still queued or running gets that run back (its id, state QUEUED or "
    "RUNNING) instead of a second job; two clicks can therefore return the same "
    "validation_run_id. Images (input_kind image with an asset_id) are queued the same way when "
    "IMAGE_VALIDATION_MODE is on (or answered by DEMO_STUBS), and 501 otherwise: the asset must be "
    "an image of the creative's study, or one generated for the creative, and its exact stored "
    "version and hash are pinned, so an edited or overlaid image (a new asset) is a new check. "
    "Image runs have their own limit of queued or running validations and a daily limit per "
    "tenant, both 429 VALIDATION_LIMIT_REACHED (retry later). Live runs also stop at the "
    "tenant's daily validation budget (429 VALIDATION_DAILY_BUDGET_REACHED). The worker also "
    "reserves every paid call's worst case before making it: a call that would take the check "
    "past the per-check cap (its calls added together) isn't made and the run needs review with "
    "reason VALIDATION_COST_LIMIT; one that would pass the daily budget, with reason "
    "VALIDATION_DAILY_BUDGET_REACHED. Poll until SUCCEEDED. "
    "Videos (input_kind video with an asset_id) are admitted the same way when "
    "VIDEO_VALIDATION_MODE is on, and 501 otherwise: the asset must be a video of the creative's "
    "study, its exact stored version and hash are pinned, and it must still meet the current "
    "upload limits (422 UNSUPPORTED_MEDIA otherwise). Videos have their own limit of queued or "
    "running validations and their own daily limit (429 VALIDATION_LIMIT_REACHED), counted apart "
    "from images. A retry with the same "
    "Idempotency-Key and body returns the original run. Each brief or caption run also stores "
    "the policy context it was checked against (see GET /validations/{validation_run_id}/context). "
    "What that context can't settle is part of the stored run: a mandatory rule with a missing "
    "source, unresolved applicability or an incomplete walk is UNABLE_TO_ASSESS, one in a "
    "conflict NEEDS_REVIEW, and a FAIL stays FAIL; the run is then never PASS. If the context "
    "can't be gathered at all (each of its database queries has a time limit), every mandatory "
    "rule is UNABLE_TO_ASSESS. Gaps on optional rules are coverage gaps only.",
    responses=_VALIDATION_CREATE,
)
async def create_validation(
    body: ValidationCreate,
    ctx: ValidationRunner,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    stubs: DemoStubsDep,
    settings: SettingsDep,
    response: Response,
) -> ValidationAccepted:
    if body.input_kind is ValidationInputKind.IMAGE and stubs is not None:
        # DEMO_STUBS keeps answering images with its labelled simulated result.
        accepted, replayed = await stubs.start_validation(db, ctx, body, idempotency_key)
    else:
        accepted, replayed = await validations.create_validation(
            db, ctx, body, idempotency_key, settings
        )
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return accepted


@router.post(
    "/validations/text-sets",
    tags=["validations"],
    status_code=status.HTTP_202_ACCEPTED,
    summary="Validate all the text of a creative version in one go",
    description="Validates every text field the version has (brief, image_text and caption; a "
    "field with no text is listed in not_provided) as ordinary validation runs, each queued or "
    "reused exactly as POST /validations does, and queues a suggestion step that runs once every "
    "field is checked. Poll GET /validations/text-sets/{text_set_id} until state is SUCCEEDED. "
    "The set's outcome is the strictest of its fields' outcomes: PASS only when every field with "
    "text passed. For each field with a failed rule the model proposes up to three replacement "
    "options (items, best first), using all the fields together; suggestions are never applied "
    "and are not validated: edit the creative and validate the new version. Every job the set "
    "queues needs a slot under the "
    "tenant's validation limit and fit in its daily validation budget; if they don't all fit, "
    "nothing is queued (429). A retry with the "
    "same Idempotency-Key and body returns the original set. A field whose equal run is already "
    "queued or running for this version (an earlier click, or POST /validations) points at "
    "that run instead of queueing another, so two sets can share a field's validation_run_id.",
    responses=_VALIDATIONS,
)
async def create_text_validation(
    body: TextSetCreate,
    ctx: ValidationRunner,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    settings: SettingsDep,
    response: Response,
) -> TextSetAccepted:
    accepted, replayed = await text_sets.create_text_set(db, ctx, body, idempotency_key, settings)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return accepted


@router.get(
    "/validations/text-sets/{text_set_id}",
    tags=["validations"],
    summary="Outcome of every text field, rolled up, and rewrite suggestions",
    responses={404: _NOT_YET[404]},
)
async def get_text_validation(text_set_id: UUID, ctx: CreativeReader, db: DbSession) -> TextSetRead:
    return await text_sets.get_text_set(db, ctx, text_set_id)


@router.get(
    "/validations/{validation_run_id}",
    tags=["validations"],
    summary="Validation outcome, gates, findings and coverage gaps",
    responses=_NOT_YET,
)
async def get_validation(
    validation_run_id: UUID, ctx: CreativeReader, db: DbSession, stubs: DemoStubsDep
) -> ValidationRunRead:
    try:
        return await validations.get_validation(db, ctx, validation_run_id)
    except NotFoundError:
        # Image runs exist only in the demo stubs' memory.
        if stubs is None:
            raise
    return await stubs.get_validation(db, ctx, validation_run_id)


@router.get(
    "/validations/{validation_run_id}/context",
    tags=["validations"],
    summary="Policy rules and evidence the run's text was checked against",
    description="The stored policy context of a brief or caption run: the rules selected by "
    "their conditions, their source clauses, disclosures and exceptions, search matches and "
    "anything retrieval couldn't settle (missing_context, never a pass). Evidence only: the "
    "outcome still comes from the rule checks. A run without stored context (older runs, or "
    "context unavailable, recorded as a coverage gap) answers 404 CONTEXT_NOT_AVAILABLE.",
    responses={
        404: {
            "model": ErrorBody,
            "description": "NOT_FOUND (no such run for the caller), or CONTEXT_NOT_AVAILABLE "
            "(the run stored no policy context).",
        }
    },
)
async def get_validation_context(
    validation_run_id: UUID, ctx: CreativeReader, db: DbSession
) -> ValidationContextRead:
    return await policy_evidence.get_validation_context(db, ctx, validation_run_id)
