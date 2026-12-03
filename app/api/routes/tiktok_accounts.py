# Connecting TikTok creator accounts (NRC-35).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import RedirectResponse

from app.api.deps import DbSession
from app.api.routes.channel_accounts import AccountAdmin
from app.core.errors import FeatureNotAvailableError
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.common import ErrorBody
from app.schemas.tiktok import (
    TikTokAccountRead,
    TikTokConnectionRead,
    TikTokConnectStart,
    TikTokConnectStarted,
)
from app.services import tiktok_accounts
from app.services.tiktok_accounts import CALLBACK_PATH, TikTokConfig, require_tiktok_config
from app.services.tiktok_api import TikTokApi

router = APIRouter(prefix="/integrations/tiktok", tags=["channel-accounts"])
callback_router = APIRouter(tags=["webhooks"])


async def get_tiktok_config(request: Request) -> TikTokConfig:
    config: TikTokConfig | None = request.app.state.tiktok_config
    return require_tiktok_config(config)


async def get_tiktok_api(request: Request) -> TikTokApi:
    api: TikTokApi | None = request.app.state.tiktok_api
    if api is None:
        raise FeatureNotAvailableError("Connecting TikTok accounts is not configured here yet.")
    return api


TikTokConfigDep = Annotated[TikTokConfig, Depends(get_tiktok_config)]
TikTokApiDep = Annotated[TikTokApi, Depends(get_tiktok_api)]
_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    501: {"model": ErrorBody, "description": "TikTok is not configured here."}
}
_WRONG_CHANNEL: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody},
    409: {"model": ErrorBody, "description": "WRONG_CHANNEL: not a TikTok account."},
}


@router.post(
    "/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a TikTok login to connect a creator account",
    description="Send the browser to authorization_url. TikTok returns it to this API, which "
    "redirects to return_path with ?tiktok_connection=<id>&tiktok_connect=confirm_account (or "
    "failed). Then read the connection and confirm the account it found.",
    responses=_NOT_CONFIGURED,
)
async def start_tiktok_connect(
    body: TikTokConnectStart, ctx: AccountAdmin, db: DbSession, config: TikTokConfigDep
) -> TikTokConnectStarted:
    return await tiktok_accounts.start_connect(db, ctx, config, body)


@router.get(
    "/connections/{connection_id}",
    summary="The TikTok account a finished login found",
    description="Only the admin who started the login can read it.",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def get_tiktok_connection(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession, config: TikTokConfigDep
) -> TikTokConnectionRead:
    return await tiktok_accounts.get_connection(db, ctx, config, connection_id)


@router.post(
    "/connections/{connection_id}/confirm",
    summary="Connect the TikTok account the login found",
    description="Nothing is connected without this explicit step by the admin who started the "
    "login. A login confirms once.",
    responses={
        404: {"model": ErrorBody},
        409: {
            "model": ErrorBody,
            "description": "CONNECT_SESSION_CLOSED, ACCOUNT_NOT_OFFERED or SOCIAL_LIMIT_REACHED.",
        },
        **_NOT_CONFIGURED,
    },
)
async def confirm_tiktok_account(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession, config: TikTokConfigDep
) -> TikTokAccountRead:
    return await tiktok_accounts.confirm_account(db, ctx, config, connection_id)


@router.post(
    "/accounts/{account_id}/reconnect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a TikTok login that refreshes one account",
    description="Same browser flow as connect. TikTok must sign in the same creator "
    "(otherwise the login fails with account_mismatch); then confirm it.",
    responses={**_WRONG_CHANNEL, **_NOT_CONFIGURED},
)
async def reconnect_tiktok_account(
    account_id: UUID,
    body: TikTokConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: TikTokConfigDep,
) -> TikTokConnectStarted:
    return await tiktok_accounts.start_connect(
        db, ctx, config, body, reconnect_account_id=account_id
    )


@router.post(
    "/accounts/{account_id}/check",
    summary="Ask TikTok for the creator's current posting options and the account's access",
    description="Call when the post screen opens: TikTok requires fresh creator info there. "
    "Shows only privacy levels the creator offers (only SELF_ONLY while the app is unaudited), "
    "which interactions are disabled, the longest video, and whether direct post and inbox "
    "upload are available.",
    responses={
        **_WRONG_CHANNEL,
        503: {"model": ErrorBody, "description": "TikTok did not answer."},
        **_NOT_CONFIGURED,
    },
)
async def check_tiktok_account(
    account_id: UUID,
    ctx: AccountAdmin,
    db: DbSession,
    config: TikTokConfigDep,
    api: TikTokApiDep,
) -> TikTokAccountRead:
    return await tiktok_accounts.check_account(db, ctx, config, api, account_id)


@router.post(
    "/accounts/{account_id}/disconnect",
    summary="Revoke the TikTok grant, stop publishing and forget the tokens",
    description="The account stays listed as DISCONNECTED. Posts already on TikTok stay there.",
    responses={**_WRONG_CHANNEL, **_NOT_CONFIGURED},
)
async def disconnect_tiktok_account(
    account_id: UUID,
    ctx: AccountAdmin,
    db: DbSession,
    config: TikTokConfigDep,
    api: TikTokApiDep,
) -> ChannelAccountRead:
    return await tiktok_accounts.disconnect(db, ctx, config, api, account_id)


@callback_router.get(CALLBACK_PATH, include_in_schema=False)
async def tiktok_oauth_callback(
    db: DbSession,
    config: TikTokConfigDep,
    api: TikTokApiDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    # Reached by the browser from TikTok, without a Cognito token: the state is the credential.
    target = await tiktok_accounts.handle_callback(
        db, config, api, state=state, code=code, error=error
    )
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    # The code is single-use, but keep this URL out of caches and Referer headers anyway.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
