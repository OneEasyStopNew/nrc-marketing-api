# The Meta ad account of a social set: opt-in ads login, binding and health check (NRC-51).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, status

from app.api.deps import DbSession, require_capability
from app.api.routes.channel_accounts import MetaConfigDep, get_meta_graph
from app.auth.access import Capability, TenantContext
from app.schemas.ad_accounts import (
    AdAccountBindRequest,
    AdAccountHealthRead,
    MetaAdsConnectionRead,
    SocialSetAdAccountRead,
)
from app.schemas.channel_accounts import MetaConnectStart, MetaConnectStarted
from app.schemas.common import ErrorBody
from app.services import meta_ads
from app.services.meta_graph import MetaAdsGraph

router = APIRouter(tags=["ad-accounts"])

# Tenant admins bind ad accounts and read their state, as they connect social accounts.
AdsAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]


# The same client (and the same test override) as the organic connect flow.
MetaAdsGraphDep = Annotated[MetaAdsGraph, Depends(get_meta_graph)]
_404: dict[int | str, dict[str, Any]] = {404: {"model": ErrorBody}}
_501: dict[int | str, dict[str, Any]] = {
    501: {"model": ErrorBody, "description": "Meta is not configured here."}
}
_503: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorBody, "description": "Meta did not answer; nothing changed."}
}


@router.post(
    "/integrations/meta/ads/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a Meta login that asks for the ads permissions",
    description="Opt-in and separate from the Pages/Instagram connect: it asks only for "
    "business_management, ads_read and ads_management. Same browser flow; Meta returns to "
    "return_path with ?meta_connection=<id>&meta_connect=select_accounts (or failed).",
    responses=_501,
)
async def start_meta_ads_connect(
    body: MetaConnectStart, ctx: AdsAdmin, db: DbSession, config: MetaConfigDep
) -> MetaConnectStarted:
    return await meta_ads.start_ads_connect(db, ctx, config, body)


@router.get(
    "/integrations/meta/ads/connections/{connection_id}",
    summary="Ad accounts a finished ads login can bind",
    description="Ad accounts the person reaches directly or through a Business portfolio. Only "
    "the admin who started the login can read it.",
    responses=_404,
)
async def get_meta_ads_connection(
    connection_id: UUID, ctx: AdsAdmin, db: DbSession
) -> MetaAdsConnectionRead:
    return await meta_ads.get_ads_connection(db, ctx, connection_id)


@router.put(
    "/social-sets/{set_id}/ad-account",
    summary="Bind an ad account from an ads login to this social set",
    description="One ad account per social set; binding again replaces it. The login binds "
    "once. Nothing is created or spent on Meta.",
    responses={
        **_404,
        409: {"model": ErrorBody, "description": "Login closed, or ad account not offered."},
        **_501,
        **_503,
    },
)
async def bind_social_set_ad_account(
    set_id: UUID,
    body: AdAccountBindRequest,
    ctx: AdsAdmin,
    db: DbSession,
    config: MetaConfigDep,
    graph: MetaAdsGraphDep,
) -> SocialSetAdAccountRead:
    return await meta_ads.bind_ad_account(db, ctx, config, graph, set_id, body)


@router.get(
    "/social-sets/{set_id}/ad-account",
    summary="The social set's ad account, its state and capabilities",
    description="As stored at the last bind or check; POST .../check asks Meta again.",
    responses=_404,
)
async def get_social_set_ad_account(
    set_id: UUID, ctx: AdsAdmin, db: DbSession
) -> SocialSetAdAccountRead:
    return await meta_ads.get_ad_account(db, ctx, set_id)


@router.post(
    "/social-sets/{set_id}/ad-account/check",
    summary="Health check: ask Meta for access, account status and rejected ads",
    description="Refreshes the token state, account_status, disable_reason, spend cap and "
    "amount spent, and lists recently disapproved ads with Meta's review feedback.",
    responses={**_404, **_501, **_503},
)
async def check_social_set_ad_account(
    set_id: UUID,
    ctx: AdsAdmin,
    db: DbSession,
    config: MetaConfigDep,
    graph: MetaAdsGraphDep,
) -> AdAccountHealthRead:
    return await meta_ads.check_ad_account(db, ctx, config, graph, set_id)


@router.post(
    "/social-sets/{set_id}/ad-account/disconnect",
    summary="Unbind the ad account and forget its token",
    description="Stays listed as DISCONNECTED. Ads on Meta are not touched.",
    responses=_404,
)
async def disconnect_social_set_ad_account(
    set_id: UUID, ctx: AdsAdmin, db: DbSession
) -> SocialSetAdAccountRead:
    return await meta_ads.disconnect_ad_account(db, ctx, set_id)
