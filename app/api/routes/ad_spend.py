# Ad spend and results per campaign and ad, with freshness and pacing (NRC-54).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.deps import DbSession, SettingsDep
from app.api.routes.ad_accounts import AdsAdmin
from app.api.routes.channel_accounts import get_meta_config
from app.schemas.ad_spend import (
    META_ID_PATTERN,
    AdCampaignPage,
    AdPage,
    AdSpendSummaryRead,
    AdSpendSyncRequestRead,
    SpendPageQuery,
    SpendWindowQuery,
)
from app.schemas.common import ErrorBody
from app.services import ad_spend

router = APIRouter(tags=["ad-spend"])

CampaignId = Annotated[str, Path(pattern=META_ID_PATTERN, description="Meta's campaign id.")]
_404: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody, "description": "Unknown set or campaign, or no ad account."}
}


@router.get(
    "/social-sets/{set_id}/ad-spend",
    summary="Spend, results and pacing alerts of the set's ad account for a date range",
    description="Totals and a daily series of the synced Meta figures, freshness of the last "
    "sync, campaigns whose spend runs ahead of budget, and NRC's imported leads, screened and "
    "enrolled with the cost per enrolled (recruitment; NOT_REPORTED until imported). Days are "
    "in the ad account's time zone. Nothing here calls Meta.",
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
    summary="Campaigns of the set's ad account with spend, results, budget, pacing and recruitment",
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
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a sync of the set's ad spend from Meta now",
    description="Marks the set due now; the scheduled sync job reads Meta on its next run (it "
    "takes sets asked for first). Nothing calls Meta in this request. At most once per "
    "AD_SPEND_MANUAL_MIN_INTERVAL_SECONDS per set. Poll GET .../ad-spend: freshness shows the "
    "outcome (last_synced_at, or last_error_code after a failure); the last synced figures stay "
    "until a sync succeeds.",
    # Meta must be set up here, as for the ad account routes (501 otherwise).
    dependencies=[Depends(get_meta_config)],
    responses={
        **_404,
        409: {"model": ErrorBody, "description": "Ad account not readable, or a sync is running."},
        429: {
            "model": ErrorBody,
            "description": "Asked for or synced moments ago, or Meta's "
            "rate limit is cooling down; see retry_after_at.",
        },
        501: {"model": ErrorBody, "description": "Meta or the ad spend sync is not set up here."},
    },
)
async def request_social_set_ad_spend_sync(
    set_id: UUID, ctx: AdsAdmin, db: DbSession, settings: SettingsDep
) -> AdSpendSyncRequestRead:
    return await ad_spend.request_sync(db, ctx.tenant_id, set_id, settings=settings)
