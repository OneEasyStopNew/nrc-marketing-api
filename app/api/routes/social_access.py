# Social sets, access groups, the capability registry, limits, history and publish checks (NRC-31).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.deps import CreativeReader, DbSession, SettingsDep, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.channel_accounts import ChannelAccountPage
from app.schemas.channel_capabilities import AccountCapabilityRead, CapabilityRegistryRead
from app.schemas.common import ErrorBody
from app.schemas.social_access import (
    AccessEventPage,
    AccessGroupCreate,
    AccessGroupDetail,
    AccessGroupPage,
    AccessGroupRead,
    AccessGroupUpdate,
    GrantRequest,
    GroupGrantRead,
    GroupMemberRead,
    PublishCheckRead,
    PublishCheckRequest,
    SetAccountBinding,
    SocialLimitsRead,
    SocialSetCreate,
    SocialSetPage,
    SocialSetRead,
    SocialSetUpdate,
)
from app.services import channel_capabilities, dispatch_gate, social_sets

router = APIRouter()

# Tenant admins manage sets, groups and grants (same capability as connecting accounts).
SocialAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]
Cursor = Annotated[UUID | None, Query(description="next_cursor from the last page.")]
Limit = Annotated[int, Query(ge=1, le=100)]
UserSubPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9_.@:-]{1,128}$")]

_404: dict[int | str, dict[str, Any]] = {404: {"model": ErrorBody}}
_409_NAME: dict[int | str, dict[str, Any]] = {
    409: {"model": ErrorBody, "description": "NAME_TAKEN (case-insensitive)."}
}


@router.get(
    "/channel-capabilities",
    tags=["channel-capabilities"],
    summary="What each network's API allows and what this app has built",
    description="One versioned record per network, with evidence links, plus whether this app "
    "publishes to the channel now (status, publishing_available). A network appearing here does "
    "not mean an account can publish: check the account's publishing_available.",
)
async def list_channel_capabilities(
    ctx: CreativeReader, settings: SettingsDep
) -> CapabilityRegistryRead:
    test_only = settings.x_access_mode == "test_only"
    return CapabilityRegistryRead(
        items=[
            channel_capabilities.channel_read(record, x_test_only=test_only)
            for record in channel_capabilities.RECORDS.values()
        ]
    )


@router.get(
    "/channel-accounts/{account_id}/capabilities",
    tags=["channel-capabilities"],
    summary="What one connected account can publish now, and why not",
    responses=_404,
)
async def get_account_capabilities(
    account_id: UUID, ctx: CreativeReader, db: DbSession
) -> AccountCapabilityRead:
    return await social_sets.account_capabilities(db, ctx, account_id)


@router.post(
    "/publish-checks",
    tags=["channel-capabilities"],
    summary="May I publish this content type to this account now?",
    description="The same check NRC-14 repeats right before sending. A block names its reason; "
    "an allowed answer carries the authorization that scheduling records.",
    responses=_404,
)
async def check_publish(
    body: PublishCheckRequest, ctx: CreativeReader, db: DbSession
) -> PublishCheckRead:
    return await dispatch_gate.publish_check(db, ctx, body)


@router.get(
    "/social-sets",
    tags=["social-sets"],
    summary="Social sets the caller can see",
    description="Admins see every set; other members see the sets their access groups grant.",
    responses={404: {"model": ErrorBody, "description": "Unknown cursor."}},
)
async def list_social_sets(
    ctx: CreativeReader, db: DbSession, cursor: Cursor = None, limit: Limit = 50
) -> SocialSetPage:
    return await social_sets.list_sets(db, ctx, after=cursor, limit=limit)


@router.post(
    "/social-sets",
    status_code=status.HTTP_201_CREATED,
    tags=["social-sets"],
    summary="Create a social set (a brand or region group of accounts)",
    responses={409: {"model": ErrorBody, "description": "NAME_TAKEN or SOCIAL_LIMIT_REACHED."}},
)
async def create_social_set(
    body: SocialSetCreate, ctx: SocialAdmin, db: DbSession
) -> SocialSetRead:
    return await social_sets.create_set(db, ctx, body)


@router.get("/social-sets/{set_id}", tags=["social-sets"], responses=_404)
async def get_social_set(set_id: UUID, ctx: CreativeReader, db: DbSession) -> SocialSetRead:
    return await social_sets.get_set(db, ctx, set_id)


@router.patch("/social-sets/{set_id}", tags=["social-sets"], responses={**_404, **_409_NAME})
async def update_social_set(
    set_id: UUID, body: SocialSetUpdate, ctx: SocialAdmin, db: DbSession
) -> SocialSetRead:
    return await social_sets.update_set(db, ctx, set_id, body)


@router.get(
    "/social-sets/{set_id}/accounts",
    tags=["social-sets"],
    summary="Accounts in a social set",
    responses=_404,
)
async def list_social_set_accounts(
    set_id: UUID, ctx: CreativeReader, db: DbSession, cursor: Cursor = None, limit: Limit = 50
) -> ChannelAccountPage:
    return await social_sets.list_set_accounts(db, ctx, set_id, after=cursor, limit=limit)


@router.put(
    "/social-sets/{set_id}/accounts/{account_id}",
    tags=["social-sets"],
    summary="Put an account in this set (moving it out of its current set)",
    description="The account keeps its id, token, state and history; only its set changes.",
    responses={
        **_404,
        409: {"model": ErrorBody, "description": "SOCIAL_LIMIT_REACHED (max_accounts_per_set)."},
    },
)
async def add_social_set_account(
    set_id: UUID, account_id: UUID, ctx: SocialAdmin, db: DbSession
) -> SetAccountBinding:
    return await social_sets.add_account(db, ctx, set_id, account_id)


@router.delete(
    "/social-sets/{set_id}/accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["social-sets"],
    summary="Take an account out of this set",
    description="The account stays connected; nobody can publish to it until it is in a set.",
    responses=_404,
)
async def remove_social_set_account(
    set_id: UUID, account_id: UUID, ctx: SocialAdmin, db: DbSession
) -> None:
    await social_sets.remove_account(db, ctx, set_id, account_id)


@router.get("/access-groups", tags=["access-groups"], responses=_404)
async def list_access_groups(
    ctx: SocialAdmin, db: DbSession, cursor: Cursor = None, limit: Limit = 50
) -> AccessGroupPage:
    return await social_sets.list_groups(db, ctx, after=cursor, limit=limit)


@router.post(
    "/access-groups",
    status_code=status.HTTP_201_CREATED,
    tags=["access-groups"],
    summary="Create an access group",
    responses=_409_NAME,
)
async def create_access_group(
    body: AccessGroupCreate, ctx: SocialAdmin, db: DbSession
) -> AccessGroupRead:
    return await social_sets.create_group(db, ctx, body)


@router.get("/access-groups/{group_id}", tags=["access-groups"], responses=_404)
async def get_access_group(group_id: UUID, ctx: SocialAdmin, db: DbSession) -> AccessGroupDetail:
    return await social_sets.get_group(db, ctx, group_id)


@router.patch("/access-groups/{group_id}", tags=["access-groups"], responses={**_404, **_409_NAME})
async def update_access_group(
    group_id: UUID, body: AccessGroupUpdate, ctx: SocialAdmin, db: DbSession
) -> AccessGroupRead:
    return await social_sets.update_group(db, ctx, group_id, body)


@router.put(
    "/access-groups/{group_id}/members/{user_sub}",
    tags=["access-groups"],
    summary="Add an active tenant member to the group",
    description="Membership in a group never adds a role, a study or another tenant.",
    responses={**_404, 409: {"model": ErrorBody, "description": "Group is full."}},
)
async def add_access_group_member(
    group_id: UUID, user_sub: UserSubPath, ctx: SocialAdmin, db: DbSession
) -> GroupMemberRead:
    return await social_sets.add_member(db, ctx, group_id, user_sub)


@router.delete(
    "/access-groups/{group_id}/members/{user_sub}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["access-groups"],
    responses=_404,
)
async def remove_access_group_member(
    group_id: UUID, user_sub: UserSubPath, ctx: SocialAdmin, db: DbSession
) -> None:
    await social_sets.remove_member(db, ctx, group_id, user_sub)


@router.put(
    "/access-groups/{group_id}/grants/{set_id}",
    tags=["access-groups"],
    summary="Give the group view or publish on a social set",
    description="Replaces any earlier permission. Posts already scheduled are re-checked "
    "right before sending.",
    responses={**_404, 409: {"model": ErrorBody, "description": "Too many grants."}},
)
async def set_access_group_grant(
    group_id: UUID, set_id: UUID, body: GrantRequest, ctx: SocialAdmin, db: DbSession
) -> GroupGrantRead:
    return await social_sets.set_grant(db, ctx, group_id, set_id, body.permission)


@router.delete(
    "/access-groups/{group_id}/grants/{set_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["access-groups"],
    responses=_404,
)
async def remove_access_group_grant(
    group_id: UUID, set_id: UUID, ctx: SocialAdmin, db: DbSession
) -> None:
    await social_sets.remove_grant(db, ctx, group_id, set_id)


@router.get(
    "/social-limits",
    tags=["social-sets"],
    summary="Configured limits, usage and any overage",
    description="A lowered limit never deletes accounts, sets, posts or history: usage above "
    "it is listed in overages and only new additions are refused.",
)
async def get_social_limits(ctx: SocialAdmin, db: DbSession) -> SocialLimitsRead:
    return await social_sets.get_limits(db, ctx)


@router.get(
    "/social-access-events",
    tags=["social-sets"],
    summary="History of sets, groups, grants, account connections and dispatch checks",
    description="Newest first. Filter by account, set or group.",
    responses={404: {"model": ErrorBody, "description": "Unknown cursor."}},
)
async def list_social_access_events(
    ctx: SocialAdmin,
    db: DbSession,
    account_id: UUID | None = None,
    social_set_id: UUID | None = None,
    group_id: UUID | None = None,
    cursor: Cursor = None,
    limit: Limit = 50,
) -> AccessEventPage:
    return await social_sets.list_events(
        db,
        ctx,
        account_id=account_id,
        social_set_id=social_set_id,
        group_id=group_id,
        after=cursor,
        limit=limit,
    )
