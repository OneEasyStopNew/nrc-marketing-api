# Analytics (NRC-45): aggregate figures for the NRC-46 dashboards, with source freshness.
# Read-only; every route needs analytics:read, and provider spend also needs spend:read.

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import AnalyticsReader, DbSession
from app.schemas.analytics import (
    AnalyticsQuery,
    GenerationAnalytics,
    SocialAnalytics,
    ValidationAnalytics,
)
from app.schemas.common import ErrorBody
from app.services.analytics import common, generation, social, validation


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
