# The tenant's people by name: a name lookup for any member, the members list for admins.

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import DbSession, TenantCtx, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.members import (
    MAX_MEMBERS_PAGE,
    MemberLookupRead,
    MemberLookupRequest,
    MemberPage,
)
from app.services import members as service

router = APIRouter(tags=["members"])

MembersAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]


@router.post(
    "/members/lookup",
    summary="Names for user ids in this tenant",
    description=(
        "Any member. One entry per distinct id, in the order asked; display_name is null for an "
        "id with no name set or that is no member of this tenant."
    ),
)
async def lookup_members(
    body: MemberLookupRequest, ctx: TenantCtx, db: DbSession
) -> MemberLookupRead:
    return await service.lookup(db, ctx, body.user_subs)


@router.get(
    "/members",
    summary="This tenant's members, by name",
    description=(
        "Admins (membership:manage). Named members first, by name, then the rest by id. q "
        "matches part of the name or the id, case ignored."
    ),
)
async def list_members(
    ctx: MembersAdmin,
    db: DbSession,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_MEMBERS_PAGE)] = 20,
) -> MemberPage:
    return await service.members(db, ctx, q=q, page=page, page_size=page_size)
