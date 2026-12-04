# Ad spend and results per campaign and ad, with freshness and pacing (NRC-54).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query

from app.api.deps import DbSession, SettingsDep
from app.api.routes.ad_accounts import AdsAdmin
from app.api.routes.channel_accounts import MetaConfigDep, get_meta_graph
from app.schemas.ad_spend import (
    META_ID_PATTERN,
    AdCampaignPage,
    AdPage,
    AdSpendSummaryRead,
    AdSpendSyncRead,
    SpendPageQuery,
    SpendWindowQuery,
)
from app.schemas.common import ErrorBody
from app.services import ad_spend
from app.services.meta_graph import MetaAdsReportGraph

router = APIRouter(tags=["ad-spend"])

# The same client (and test override) as the ad account routes.
MetaAdsReportGraphDep = Annotated[MetaAdsReportGraph, Depends(get_meta_graph)]
CampaignId = Annotated[str, Path(pattern=META_ID_PATTERN, description="Meta's campaign id.")]
_404: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody, "description": "Unknown set or campaign, or no ad account."}
}


@router.get(
    "/social-sets/{set_id}/ad-spend",
    summary="Spend, results and pacing alerts of the set's ad account for a date range",
    description="Totals and a daily series of the synced Meta figures, freshness of the last "
    "sync, campaigns whose spend runs ahead of budget, and the figures that come after 15 Dec. "
    "Days are in the ad account's time zone. Nothing here calls Meta.",
    responses=_404,
)
async def get_social_set_ad_spend(
    set_id: UUID,
    query: Annotated[SpendWindowQuery, Query()],
    ctx: AdsAdmin,
    db: DbSession,
    settings: SettingsDep,
) -> AdSpendSummaryRead:
    return await ad_spend.spend_summary(db, ctx.tenant_id, set_id, query, settings)


@router.get(
    "/social-sets/{set_id}/ad-campaigns",
    summary="Campaigns of the set's ad account with spend, results, budget and pacing",
    description="As Meta reported them at the last sync, ordered by Meta campaign id.",
    responses=_404,
)
async def list_social_set_ad_campaigns(
    set_id: UUID,
    query: Annotated[SpendPageQuery, Query()],
    ctx: AdsAdmin,
    db: DbSession,
    settings: SettingsDep,
) -> AdCampaignPage:
    return await ad_spend.list_campaigns(db, ctx.tenant_id, set_id, query, settings)


@router.get(
    "/social-sets/{set_id}/ad-campaigns/{campaign_id}/ads",
    summary="Ads of one campaign with their status, spend and results",
    responses=_404,
)
async def list_social_set_campaign_ads(
    set_id: UUID,
    campaign_id: CampaignId,
    query: Annotated[SpendPageQuery, Query()],
    ctx: AdsAdmin,
    db: DbSession,
    settings: SettingsDep,
) -> AdPage:
    return await ad_spend.list_ads(db, ctx.tenant_id, set_id, campaign_id, query, settings)


@router.post(
    "/social-sets/{set_id}/ad-spend/sync",
    summary="Sync the set's ad spend from Meta now",
    description="The same read-only sync the schedule runs. At most once per "
    "AD_SPEND_MANUAL_MIN_INTERVAL_SECONDS per set. When Meta fails or throttles, the failure "
    "is recorded, the last synced figures stay, and the answer is 503.",
    responses={
        **_404,
        409: {"model": ErrorBody, "description": "Ad account not readable, or a sync is running."},
        429: {"model": ErrorBody, "description": "Synced moments ago; see retry_after_at."},
        501: {"model": ErrorBody, "description": "Meta or the ad spend sync is not set up here."},
        503: {"model": ErrorBody, "description": "Meta failed or throttled; figures kept."},
    },
)
async def sync_social_set_ad_spend(
    set_id: UUID,
    ctx: AdsAdmin,
    db: DbSession,
    settings: SettingsDep,
    config: MetaConfigDep,
    graph: MetaAdsReportGraphDep,
) -> AdSpendSyncRead:
    return await ad_spend.manual_sync(
        db, ctx.tenant_id, set_id, graph=graph, cipher=config.cipher, settings=settings
    )
