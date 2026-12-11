# Connecting X accounts (NRC-71). Listing and disconnecting are the shared channel-account
# endpoints (NRC-13); sets, groups and the publish gate are NRC-31.

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, status
from fastapi.responses import RedirectResponse

from app.api.deps import DbSession
from app.api.routes.channel_accounts import AccountAdmin
from app.api.x_deps import XApiDep, XConfigDep
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.common import ErrorBody
from app.schemas.x import XConfirmRequest, XConnectionRead, XConnectStart, XConnectStarted
from app.services import x_accounts
from app.services.x_accounts import CALLBACK_PATH

router = APIRouter(tags=["x"])
callback_router = APIRouter(tags=["webhooks"])

_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    501: {
        "model": ErrorBody,
        "description": "X is not configured here (waiting for platform access).",
    }
}
_UNAVAILABLE: dict[str, Any] = {"model": ErrorBody, "description": "X did not answer."}


@router.post(
    "/integrations/x/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start an X login to connect an X account",
    description="Send the browser to authorization_url (OAuth 2.0 with PKCE). X returns it to "
    "this API, which redirects to return_path with ?x_connection=<id>&x_connect=confirm_account "
    "(or failed). Then read the connection and confirm the account it shows.",
    responses=_NOT_CONFIGURED,
)
async def start_x_connect(
    body: XConnectStart, ctx: AccountAdmin, db: DbSession, config: XConfigDep
) -> XConnectStarted:
    return await x_accounts.start_connect(db, ctx, config, body)


@router.get(
    "/integrations/x/connections/{connection_id}",
    summary="The X account a finished login can bind",
    description="Only the admin who started the login can read it.",
    responses={404: {"model": ErrorBody}},
)
async def get_x_connection(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession
) -> XConnectionRead:
    return await x_accounts.get_connection(db, ctx, connection_id)


@router.post(
    "/integrations/x/connections/{connection_id}/confirm",
    summary="Bind the X account the admin confirmed",
    description="Nothing is bound without this step. x_user_id must be the account the login "
    "returned. A login binds once.",
    responses={
        404: {"model": ErrorBody},
        409: {
            "model": ErrorBody,
            "description": "Login closed, another account, or SOCIAL_LIMIT_REACHED.",
        },
        503: _UNAVAILABLE,
        **_NOT_CONFIGURED,
    },
)
async def confirm_x_account(
    connection_id: UUID,
    body: XConfirmRequest,
    ctx: AccountAdmin,
    db: DbSession,
    config: XConfigDep,
    api: XApiDep,
) -> ChannelAccountRead:
    return await x_accounts.confirm_account(db, ctx, config, api, connection_id, body)


@router.post(
    "/integrations/x/accounts/{account_id}/reconnect",
    status_code=status.HTTP_201_CREATED,
    summary="Start an X login that refreshes one account",
    description="Same browser flow as connect; the callback refreshes this account directly when "
    "the same X account logs in (x_connect=reconnected), otherwise failed with reason "
    "account_mismatch.",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def reconnect_x_account(
    account_id: UUID,
    body: XConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: XConfigDep,
) -> XConnectStarted:
    return await x_accounts.start_connect(db, ctx, config, body, reconnect_account_id=account_id)


@router.post(
    "/integrations/x/accounts/{account_id}/check",
    summary="Ask X for the account's access and permissions now",
    description="Refreshes the token (X rotates it) and reads the account. Marks the account "
    "REVOKED when X no longer accepts it.",
    responses={404: {"model": ErrorBody}, 503: _UNAVAILABLE, **_NOT_CONFIGURED},
)
async def check_x_account(
    account_id: UUID,
    ctx: AccountAdmin,
    db: DbSession,
    config: XConfigDep,
    api: XApiDep,
) -> ChannelAccountRead:
    return await x_accounts.check_account(db, ctx, config, api, account_id)


@callback_router.get(CALLBACK_PATH, include_in_schema=False)
async def x_oauth_callback(
    db: DbSession,
    config: XConfigDep,
    api: XApiDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    # Reached by the browser from X, without a Cognito token: the state is the credential.
    target = await x_accounts.handle_callback(db, config, api, state=state, code=code, error=error)
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    # The code is single-use and PKCE-bound, but keep this URL out of caches and Referer headers.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
