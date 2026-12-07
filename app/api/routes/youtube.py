# Connecting YouTube channels through Google sign-in (NRC-37). Listing and disconnecting use the
# shared /channel-accounts routes.

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, status
from fastapi.responses import RedirectResponse

from app.api.deps import DbSession
from app.api.routes.channel_accounts import AccountAdmin
from app.api.youtube_deps import YouTubeApiDep, YouTubeConfigDep
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.common import ErrorBody
from app.schemas.youtube import (
    YouTubeBindRequest,
    YouTubeConnectionRead,
    YouTubeConnectStart,
    YouTubeConnectStarted,
)
from app.services import youtube_accounts
from app.services.youtube_accounts import CALLBACK_PATH

router = APIRouter(tags=["youtube"])
callback_router = APIRouter(tags=["webhooks"])

_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    501: {"model": ErrorBody, "description": "Google sign-in is not configured here."}
}
_GOOGLE_DOWN: dict[str, Any] = {"model": ErrorBody, "description": "Google did not answer."}


@router.post(
    "/integrations/youtube/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a Google sign-in to connect a YouTube channel",
    description="Send the browser to authorization_url. Google returns it to this API, which "
    "redirects to return_path with ?youtube_connection=<id>&youtube_connect=select_channel (or "
    "failed). Then read the connection and bind the channel the admin picks.",
    responses=_NOT_CONFIGURED,
)
async def start_youtube_connect(
    body: YouTubeConnectStart, ctx: AccountAdmin, db: DbSession, config: YouTubeConfigDep
) -> YouTubeConnectStarted:
    return await youtube_accounts.start_connect(db, ctx, config, body)


@router.get(
    "/integrations/youtube/connections/{connection_id}",
    summary="Channels a finished Google sign-in can connect",
    description="Only the admin who started the sign-in can read it.",
    responses={404: {"model": ErrorBody}},
)
async def get_youtube_connection(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession
) -> YouTubeConnectionRead:
    return await youtube_accounts.get_connection(db, ctx, connection_id)


@router.post(
    "/integrations/youtube/connections/{connection_id}/channel",
    summary="Connect the channel the admin picked",
    description="Nothing is connected without this explicit choice, and only by the admin who "
    "started the sign-in. The channel must be one the sign-in listed. A sign-in connects once.",
    responses={
        404: {"model": ErrorBody},
        409: {
            "model": ErrorBody,
            "description": "Sign-in closed, channel not offered, channel connected in another "
            "workspace (ACCOUNT_IN_USE_ELSEWHERE) or account limit reached.",
        },
        503: _GOOGLE_DOWN,
        **_NOT_CONFIGURED,
    },
)
async def bind_youtube_channel(
    connection_id: UUID,
    body: YouTubeBindRequest,
    ctx: AccountAdmin,
    db: DbSession,
    config: YouTubeConfigDep,
    api: YouTubeApiDep,
) -> ChannelAccountRead:
    return await youtube_accounts.bind_channel(db, ctx, config, api, connection_id, body)


@router.post(
    "/integrations/youtube/channels/{account_id}/reconnect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a Google sign-in that refreshes one channel",
    description="Same browser flow as connect; the callback refreshes this channel directly and "
    "redirects with youtube_connect=reconnected (or failed).",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def reconnect_youtube_channel(
    account_id: UUID,
    body: YouTubeConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: YouTubeConfigDep,
) -> YouTubeConnectStarted:
    return await youtube_accounts.start_connect(
        db, ctx, config, body, reconnect_account_id=account_id
    )


@router.post(
    "/integrations/youtube/channels/{account_id}/check",
    summary="Ask Google for the channel's current access and permissions",
    description="Refreshes the access token and reads the channel (1 quota unit).",
    responses={404: {"model": ErrorBody}, 503: _GOOGLE_DOWN, **_NOT_CONFIGURED},
)
async def check_youtube_channel(
    account_id: UUID,
    ctx: AccountAdmin,
    db: DbSession,
    config: YouTubeConfigDep,
    api: YouTubeApiDep,
) -> ChannelAccountRead:
    return await youtube_accounts.check_channel(db, ctx, config, api, account_id)


@callback_router.get(CALLBACK_PATH, include_in_schema=False)
async def youtube_oauth_callback(
    db: DbSession,
    config: YouTubeConfigDep,
    api: YouTubeApiDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    # Reached by the browser from Google, without a Cognito token: the state is the credential.
    target = await youtube_accounts.handle_callback(
        db, config, api, state=state, code=code, error=error
    )
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    # The code is single-use and PKCE-bound, but keep this URL out of caches and Referer headers.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
