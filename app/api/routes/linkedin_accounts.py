# Connecting LinkedIn organization Pages and member profiles (NRC-36).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import RedirectResponse

from app.api.deps import CreativeReader, DbSession, require_capability
from app.auth.access import Capability, TenantContext
from app.core.errors import FeatureNotAvailableError
from app.schemas.channel_accounts import ChannelAccountList, ChannelAccountRead
from app.schemas.common import ErrorBody
from app.schemas.linkedin import (
    LinkedInAccountRead,
    LinkedInBindRequest,
    LinkedInConnectionRead,
    LinkedInConnectStart,
    LinkedInConnectStarted,
)
from app.services import linkedin_accounts
from app.services.linkedin_accounts import CALLBACK_PATH, LinkedInConfig, require_config
from app.services.linkedin_api import LinkedInApi

router = APIRouter(tags=["linkedin"])
callback_router = APIRouter(tags=["webhooks"])

# The tenant admin connects accounts, as for Meta (NRC-13).
AccountAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]


async def get_linkedin_config(request: Request) -> LinkedInConfig:
    config: LinkedInConfig | None = request.app.state.linkedin_config
    return require_config(config)


async def get_linkedin_api(request: Request) -> LinkedInApi:
    api: LinkedInApi | None = request.app.state.linkedin_api
    if api is None:
        raise FeatureNotAvailableError("Connecting LinkedIn accounts is not configured here yet.")
    return api


ConfigDep = Annotated[LinkedInConfig, Depends(get_linkedin_config)]
ApiDep = Annotated[LinkedInApi, Depends(get_linkedin_api)]
_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    501: {"model": ErrorBody, "description": "LinkedIn is not configured here."}
}
_UNAVAILABLE: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorBody, "description": "LinkedIn did not answer."}
}


@router.post(
    "/integrations/linkedin/connect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a LinkedIn login to connect Pages (and the member, when enabled)",
    description="Send the browser to authorization_url. LinkedIn returns it to this API, which "
    "redirects to return_path with ?linkedin_connection=<id>&linkedin_connect=select_accounts "
    "(or failed). Then read the connection and bind the accounts the user picks.",
    responses=_NOT_CONFIGURED,
)
async def start_linkedin_connect(
    body: LinkedInConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: ConfigDep,
    api: ApiDep,
) -> LinkedInConnectStarted:
    return await linkedin_accounts.start_connect(db, ctx, config, api, body)


@router.get(
    "/integrations/linkedin/connections/{connection_id}",
    summary="Pages and member a finished LinkedIn login can bind",
    description="Only the user who started the login can read it. Pages where the member has no "
    "Administrator or Content admin role are listed with can_publish false.",
    responses={404: {"model": ErrorBody}},
)
async def get_linkedin_connection(
    connection_id: UUID, ctx: AccountAdmin, db: DbSession
) -> LinkedInConnectionRead:
    return await linkedin_accounts.get_connection(db, ctx, connection_id)


@router.post(
    "/integrations/linkedin/connections/{connection_id}/accounts",
    summary="Bind the LinkedIn accounts the user picked",
    description="Nothing is bound without this explicit choice. Each account must be one the "
    "login listed, and the Page role is read from LinkedIn again. A login binds once.",
    responses={
        404: {"model": ErrorBody},
        409: {
            "model": ErrorBody,
            "description": "Login closed, account not offered, or SOCIAL_LIMIT_REACHED.",
        },
        **_UNAVAILABLE,
        **_NOT_CONFIGURED,
    },
)
async def bind_linkedin_accounts(
    connection_id: UUID,
    body: LinkedInBindRequest,
    ctx: AccountAdmin,
    db: DbSession,
    config: ConfigDep,
    api: ApiDep,
) -> ChannelAccountList:
    return await linkedin_accounts.bind_accounts(db, ctx, config, api, connection_id, body)


@router.get(
    "/integrations/linkedin/accounts/{account_id}",
    summary="A LinkedIn account: author URN, API version and readable statistics",
    description="Content types and availability are in GET /channel-accounts/{id}/capabilities.",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def get_linkedin_account(
    account_id: UUID, ctx: CreativeReader, db: DbSession, config: ConfigDep
) -> LinkedInAccountRead:
    return await linkedin_accounts.get_account(db, ctx, config, account_id)


@router.post(
    "/integrations/linkedin/accounts/{account_id}/reconnect",
    status_code=status.HTTP_201_CREATED,
    summary="Start a LinkedIn login that refreshes one account",
    description="Same browser flow as connect; the callback refreshes this account directly and "
    "redirects with linkedin_connect=reconnected (or failed).",
    responses={404: {"model": ErrorBody}, **_NOT_CONFIGURED},
)
async def reconnect_linkedin_account(
    account_id: UUID,
    body: LinkedInConnectStart,
    ctx: AccountAdmin,
    db: DbSession,
    config: ConfigDep,
    api: ApiDep,
) -> LinkedInConnectStarted:
    return await linkedin_accounts.start_connect(
        db, ctx, config, api, body, reconnect_account_id=account_id
    )


@router.post(
    "/integrations/linkedin/accounts/{account_id}/check",
    summary="Ask LinkedIn for the account's current access, permissions and Page role",
    description="Refreshes the access token when it is close to expiry.",
    responses={404: {"model": ErrorBody}, **_UNAVAILABLE, **_NOT_CONFIGURED},
)
async def check_linkedin_account(
    account_id: UUID, ctx: AccountAdmin, db: DbSession, config: ConfigDep, api: ApiDep
) -> ChannelAccountRead:
    return await linkedin_accounts.check_account(db, ctx, config, api, account_id)


@callback_router.get(CALLBACK_PATH, include_in_schema=False)
async def linkedin_oauth_callback(
    db: DbSession,
    config: ConfigDep,
    api: ApiDep,
    state: Annotated[str | None, Query(max_length=200)] = None,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    # Reached by the browser from LinkedIn, without a Cognito token: the state is the credential.
    target = await linkedin_accounts.handle_callback(
        db, config, api, state=state, code=code, error=error
    )
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    # The code is single-use, but keep this URL out of caches and Referer headers anyway.
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response
