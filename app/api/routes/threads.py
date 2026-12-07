# Connecting Threads profiles (NRC-34). Listing and disconnecting are the shared channel-account
# endpoints (NRC-13); sets, groups and the publish gate are NRC-31.

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import RedirectResponse

from app.api.deps import DbSession
from app.api.routes.channel_accounts import AccountAdmin
from app.core.errors import FeatureNotAvailableError
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.common import ErrorBody
from app.schemas.threads import (
    ThreadsConfirmRequest,
    ThreadsConnectionRead,
    ThreadsConnectStart,
    ThreadsConnectStarted,
)
from app.services import threads_accounts
from app.services.threads_accounts import CALLBACK_PATH, ThreadsConfig, require_threads_config
from app.services.threads_api import ThreadsApi

router = APIRouter(tags=["threads"])
callback_router = APIRouter(tags=["webhooks"])


async def get_threads_config(request: Request) -> ThreadsConfig:
    config: ThreadsConfig | None = request.app.state.threads_config
    return require_threads_config(config)


async def get_threads_api(request: Request) -> ThreadsApi:
    api: ThreadsApi | None = request.app.state.threads_api
    if api is None:
        raise FeatureNotAvailableError("Connecting Threads accounts is not configured here yet.")
    return api


ThreadsConfigDep = Annotated[ThreadsConfig, Depends(get_threads_config)]
ThreadsApiDep = Annotated[ThreadsApi, Depends(get_threads_api)]
_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    501: {"model": ErrorBody, "description": "Threads is not configured here."}
}
_UNAVAILABLE: dict[str, Any] = {"model": ErrorBody, "description": "Threads did not answer."}


@router.post(
    "/integrations/threads/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a Threads login to connect a profile",
    description="Send the browser to authorization_url. Threads returns it to this API, which "
    "redirects to return_path with ?threads_connection=<id>&threads_connect=confirm_account (or "
    "failed). Then read the connection and confirm the profile it shows.",
    responses=_NOT_CONFIGURED,
)
async def start_threads_connect(
    body: ThreadsConnectStart, ctx: AccountAdmin, db: DbSession, config: ThreadsConfigDep
) -> ThreadsConnectStarted:
    return await threads_accounts.start_connect(db, ctx, config, body)


@router.get(
    "/integrations/threads/connections/{connection_id}",
    summary="The Threads profile a finished login can bind",
    description="Only the admin who started the login can read it.",
    responses={404: {"model": ErrorBody}},
)
async def get_threads_connection(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession
) -> ThreadsConnectionRead:
    return await threads_accounts.get_connection(db, ctx, connection_id)


@router.post(
    "/integrations/threads/connections/{connection_id}/confirm",
    summary="Bind the Threads profile the admin confirmed",
    description="Nothing is bound without this step. threads_user_id must be the profile the "
    "login returned. A login binds once.",
    responses={
        404: {"model": ErrorBody},
        409: {
            "model": ErrorBody,
            "description": "Login closed, another profile, or SOCIAL_LIMIT_REACHED.",
        },
        503: _UNAVAILABLE,
        **_NOT_CONFIGURED,
    },
)
async def confirm_threads_account(
    connection_id: UUID,
    body: ThreadsConfirmRequest,
    ctx: AccountAdmin,
    db: DbSession,
    config: ThreadsConfigDep,
    api: ThreadsApiDep,
) -> ChannelAccountRead:
    return await threads_accounts.confirm_account(db, ctx, config, api, connection_id, body)


@router.post(
    "/integrations/threads/accounts/{account_id}/reconnect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a Threads login that refreshes one account",
    description="Same browser flow as connect; the callback refreshes this account directly when "
    "the same Threads profile logs in (threads_connect=reconnected), otherwise failed with "
    "reason account_mismatch.",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def reconnect_threads_account(
    account_id: UUID,
    body: ThreadsConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: ThreadsConfigDep,
) -> ThreadsConnectStarted:
    return await threads_accounts.start_connect(
        db, ctx, config, body, reconnect_account_id=account_id
    )


@router.post(
    "/integrations/threads/accounts/{account_id}/check",
    summary="Ask Threads for the account's access and permissions now",
    description="Marks the account EXPIRED or REVOKED when Threads no longer accepts it, and "
    "refreshes the 60-day token when 30 days or less are left.",
    responses={404: {"model": ErrorBody}, 503: _UNAVAILABLE, **_NOT_CONFIGURED},
)
async def check_threads_account(
    account_id: UUID,
    ctx: AccountAdmin,
    db: DbSession,
    config: ThreadsConfigDep,
    api: ThreadsApiDep,
) -> ChannelAccountRead:
    return await threads_accounts.check_account(db, ctx, config, api, account_id)


@callback_router.get(CALLBACK_PATH, include_in_schema=False)
async def threads_oauth_callback(
    db: DbSession,
    config: ThreadsConfigDep,
    api: ThreadsApiDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    # Reached by the browser from Threads, without a Cognito token: the state is the credential.
    target = await threads_accounts.handle_callback(
        db, config, api, state=state, code=code, error=error
    )
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    # The code is single-use, but keep this URL out of caches and Referer headers anyway.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
