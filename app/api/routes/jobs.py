# Generation jobs: accept a durable job, then poll its persisted state.
# With DEMO_STUBS=true the demo stubs answer instead, so the stubbed assets, image checks and
# export (which only know stub jobs) keep working until storage lands (NRC-3).

from uuid import UUID

from fastapi import APIRouter, Request, Response, status

from app.api.deps import (
    CreativeReader,
    DbSession,
    DemoStubsDep,
    GenerationRunner,
    IdempotencyKey,
    SettingsDep,
)
from app.core.errors import FeatureNotAvailableError
from app.schemas.common import ErrorBody
from app.schemas.jobs import CreativeJobCreate, GenerationModelList, JobAccepted, JobRead
from app.schemas.video_models import VideoAudioFilter, VideoModelList, VideoSort
from app.services import jobs, video_models

router = APIRouter(tags=["jobs"])


@router.post(
    "/creative-jobs",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start image or video generation for a validated brief (D3, NRC-10)",
    description="Returns at once; poll the Location URL. A retry with the same Idempotency-Key "
    "and body returns the original job with Idempotent-Replayed: true. kind video_generation "
    "also needs duration_seconds and aspect_ratio (and audio for sound): see GET /video-models. "
    "Images and video have separate active-job and daily-credit limits.",
    responses={
        404: {"model": ErrorBody, "description": "Creative not found or not permitted."},
        409: {
            "model": ErrorBody,
            "description": "GENERATION_NOT_ELIGIBLE (details.reason), VALIDATION_NOT_PASSED "
            '(details.validation_run_id and status; details.input_kind is "image_text" when '
            "the draft's image text is what has not passed, absent when it is the brief), or "
            "Idempotency-Key reused.",
        },
        412: {"model": ErrorBody, "description": "Not the current creative version."},
        422: {
            "model": ErrorBody,
            "description": "Invalid fields, or GENERATION_REQUEST_INVALID: details.reason is "
            "MODEL_NOT_ENABLED, IMAGE_TEXT_REQUIRED (the model is for images with text and the "
            "draft has none), IMAGE_TEXT_NOT_SUPPORTED (the draft has image text and the model "
            "cannot render it), IMAGE_TEXT_INVALID (a line the model cannot show exactly, such as "
            "one with a quote mark, or image text that no longer fits next to the brief) or "
            "BRIEF_TOO_LONG (with max_brief_chars). Video jobs add VIDEO_OPTION_MISSING (with "
            "field), VIDEO_OPTION_NOT_FOR_IMAGE, DURATION_NOT_ALLOWED (with allowed_seconds), "
            "AUDIO_NOT_SUPPORTED, ASPECT_RATIO_NOT_SUPPORTED (with aspect_ratios) and "
            "COST_ABOVE_LIMIT (with max_seconds, the longest clip that fits the per-clip limit, "
            "or null).",
        },
        501: {
            "model": ErrorBody,
            "description": "Demo stub mode (DEMO_STUBS) has no video generation.",
        },
        429: {
            "model": ErrorBody,
            "description": "GENERATION_LIMIT_REACHED: active jobs or daily credits of this kind "
            "(details.reason ACTIVE_JOB_LIMIT or CREDIT_CEILING; retryable).",
        },
    },
)
async def create_creative_job(
    body: CreativeJobCreate,
    ctx: GenerationRunner,
    db: DbSession,
    settings: SettingsDep,
    idempotency_key: IdempotencyKey,
    stubs: DemoStubsDep,
    request: Request,
    response: Response,
) -> JobAccepted:
    if stubs is not None:
        accepted, replayed = await stubs.start_generation(db, ctx, body, idempotency_key)
    else:
        accepted, replayed = await jobs.accept_creative_job(
            db, ctx, body, idempotency_key, settings
        )
    # The poll route's own path, so the API prefix has one source (app.main.API_PREFIX).
    response.headers["Location"] = request.app.url_path_for("get_job", job_id=str(accepted.job_id))
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return accepted


@router.get(
    "/generation-models",
    summary="Image models a job may choose, with the brief room each leaves (F24)",
)
async def list_generation_models(ctx: CreativeReader, settings: SettingsDep) -> GenerationModelList:
    # Tenant membership is still checked (ctx); the list itself is the same for every tenant.
    del ctx
    return jobs.list_generation_models(settings)


@router.get(
    "/video-models",
    summary="Video models a creator may choose, with price, lengths and audio (NRC-10)",
    description="Lists the enabled, pinned video models in the configured order. `audio=with` "
    "keeps models with a priced audio switch, `audio=without` those with none. `sort=price` "
    "orders by silent price per second; `sort=quality` by our own score, best first, with "
    "unmeasured models last. Prices are estimates, not billed amounts. Same list for every "
    "tenant.",
)
async def list_video_models(
    ctx: CreativeReader,
    settings: SettingsDep,
    audio: VideoAudioFilter | None = None,
    sort: VideoSort | None = None,
) -> VideoModelList:
    del ctx
    return video_models.list_video_models(
        settings.enabled_video_models,
        settings.video_model,
        settings.video_max_cost_usd_per_clip,
        audio,
        sort,
    )


@router.get(
    "/jobs/{job_id}",
    summary="Persisted job state; polling never starts another generation (D3)",
    responses={404: {"model": ErrorBody}},
)
async def get_job(job_id: UUID, ctx: CreativeReader, db: DbSession, stubs: DemoStubsDep) -> JobRead:
    if stubs is not None:
        return await stubs.get_job(db, ctx, job_id)
    return await jobs.get_job(db, ctx, job_id)


@router.post(
    "/jobs/{job_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request cancellation of a job (NRC-6)",
    description="Records a durable cancel request and returns the job; the worker stops it and "
    "settles credits, so poll the job for CANCELLED. Repeating it is harmless (no "
    "Idempotency-Key). Not available while DEMO_STUBS=true (501).",
    responses={
        404: {"model": ErrorBody, "description": "Job not found or not permitted."},
        409: {
            "model": ErrorBody,
            "description": "JOB_NOT_CANCELLABLE: the job already finished (details.state).",
        },
        501: {"model": ErrorBody, "description": "Not available while DEMO_STUBS=true."},
        503: {
            "model": ErrorBody,
            "description": "DEPENDENCY_UNAVAILABLE: the job is busy; retry shortly (retryable).",
        },
    },
)
async def cancel_job(
    job_id: UUID,
    ctx: GenerationRunner,
    db: DbSession,
    settings: SettingsDep,
    stubs: DemoStubsDep,
) -> JobRead:
    if stubs is not None:
        # Stub jobs live in memory; there is nothing durable to cancel.
        raise FeatureNotAvailableError("Job cancellation is not available in demo stub mode.")
    return await jobs.request_cancel(db, ctx, job_id, settings)
