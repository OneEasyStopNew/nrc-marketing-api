# Analytics (NRC-45): aggregate figures for the NRC-46 dashboards, with source freshness, and
# asynchronous exports of the same figures. Every route needs analytics:read; provider spend
# also needs spend:read.

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.api.deps import (
    AnalyticsReader,
    DbSession,
    IdempotencyKey,
    SettingsDep,
    StorageDep,
    get_storage,
)
from app.schemas.analytics import (
    AnalyticsQuery,
    GenerationAnalytics,
    SocialAnalytics,
    ValidationAnalytics,
)
from app.schemas.analytics_exports import (
    AnalyticsExportCreate,
    AnalyticsExportDownload,
    AnalyticsExportRead,
)
from app.schemas.common import ErrorBody
from app.services.analytics import common, exports, generation, social, validation


async def _no_store(response: Response) -> None:
    # Tenant figures: never kept by browsers, CDNs or shared proxies, and never shown stale.
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/analytics", tags=["analytics"], dependencies=[Depends(_no_store)])

AnalyticsFilters = Annotated[AnalyticsQuery, Query()]
_ERRORS: dict[int | str, dict[str, object]] = {
    404: {"model": ErrorBody, "description": "study_id is not one of your studies."},
    422: {
        "model": ErrorBody,
        "description": "Invalid filters (VALIDATION_FAILED), or UNKNOWN_TIME_ZONE.",
    },
}


@router.get(
    "/generation",
    summary="Image generation: jobs, outcomes, durations, credits and provider spend",
    description="Counts every image job created inside the window, in your studies. spend is "
    "unavailable (NOT_PERMITTED) without spend:read. Estimates are never reported as actual cost.",
    responses=_ERRORS,
)
async def get_generation_analytics(
    filters: AnalyticsFilters, ctx: AnalyticsReader, db: DbSession
) -> GenerationAnalytics:
    scope = await common.resolve_scope(db, ctx, filters)
    return await generation.generation_analytics(db, scope)


@router.get(
    "/validation",
    summary="Validation: outcomes, rule issues, coverage gaps and correction cycles",
    description="Counts every validation run created inside the window, in your studies. image "
    "also counts each checked asset once, by its latest finished image run (NRC-8).",
    responses=_ERRORS,
)
async def get_validation_analytics(
    filters: AnalyticsFilters, ctx: AnalyticsReader, db: DbSession
) -> ValidationAnalytics:
    scope = await common.resolve_scope(db, ctx, filters)
    return await validation.validation_analytics(db, scope)


@router.get(
    "/social",
    summary="Social posts: approvals, confirmed publications and Meta engagement",
    description="Approvals decided and posts confirmed inside the window, and the lifetime "
    "engagement of confirmed Facebook and Instagram posts as the post insights job last "
    "collected it, per post, account, network and local publish day. No figure is summed across "
    "networks, reach is never summed, and a metric Meta didn't give is unavailable with a "
    "reason. Per-post usage waits on the usage ledger (NRC-42).",
    responses=_ERRORS,
)
async def get_social_analytics(
    filters: AnalyticsFilters, ctx: AnalyticsReader, db: DbSession
) -> SocialAnalytics:
    scope = await common.resolve_scope(db, ctx, filters)
    return await social.social_analytics(db, scope)


_EXPORT_NOT_FOUND: dict[int | str, dict[str, object]] = {
    404: {"model": ErrorBody, "description": "No such export of yours in this tenant."},
}


@router.post(
    "/exports",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Request a file of the analytics figures (CSV or JSON), built in the background",
    description="Takes the read endpoints' filters. Returns at once in state queued; poll the "
    "Location URL until ready, then call download. The file holds the same aggregates as "
    "/analytics/generation, /validation and /social for your studies (and provider spend only "
    "with spend:read), and no personal data. A retry with the same Idempotency-Key and body "
    "returns the original export with Idempotent-Replayed: true.",
    responses={
        **_ERRORS,
        409: {"model": ErrorBody, "description": "Idempotency-Key reused with another body."},
        429: {
            "model": ErrorBody,
            "description": "ANALYTICS_EXPORT_LIMIT_REACHED: too many exports queued or running "
            "for the tenant (retryable).",
        },
        503: {"model": ErrorBody, "description": "Export storage is not configured."},
    },
    dependencies=[Depends(get_storage)],
)
async def create_analytics_export(
    body: AnalyticsExportCreate,
    ctx: AnalyticsReader,
    db: DbSession,
    settings: SettingsDep,
    idempotency_key: IdempotencyKey,
    request: Request,
    response: Response,
) -> AnalyticsExportRead:
    export, replayed = await exports.request_export(db, ctx, body, idempotency_key, settings)
    response.headers["Location"] = request.app.url_path_for(
        "get_analytics_export", export_id=str(export.export_id)
    )
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return export


@router.get(
    "/exports/{export_id}",
    summary="An analytics export's state",
    description="queued, running, ready, failed or expired. Only the requester sees an export, "
    "and only while their studies (and spend:read, if it holds spend) still cover it.",
    responses=_EXPORT_NOT_FOUND,
)
async def get_analytics_export(
    export_id: UUID, ctx: AnalyticsReader, db: DbSession
) -> AnalyticsExportRead:
    return await exports.get_export(db, ctx, export_id)


@router.get(
    "/exports/{export_id}/download",
    summary="A short-lived link to a ready export's file",
    description="The link is valid for ANALYTICS_EXPORT_URL_TTL_SECONDS at most and never past "
    "the export's expiry; ask again for a fresh one. Do not store or log it.",
    responses={
        **_EXPORT_NOT_FOUND,
        409: {
            "model": ErrorBody,
            "description": "ANALYTICS_EXPORT_NOT_READY: details.state is queued, running or "
            "failed.",
        },
        410: {"model": ErrorBody, "description": "ANALYTICS_EXPORT_EXPIRED: request a new one."},
        503: {"model": ErrorBody, "description": "Export storage is unavailable."},
    },
)
async def download_analytics_export(
    export_id: UUID,
    ctx: AnalyticsReader,
    db: DbSession,
    storage: StorageDep,
    settings: SettingsDep,
) -> AnalyticsExportDownload:
    return await exports.download(db, ctx, export_id, storage, settings)
