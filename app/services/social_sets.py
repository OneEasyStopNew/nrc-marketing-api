"""Social sets, access groups, grants, limits and the access history (NRC-31).

Writes are admin-only (the routes require membership:manage) and each one is recorded in
social_access_events in the same transaction. Account rows are never changed here: moving an
account between sets changes only its binding, so ownership, tokens and history stay put.
"""

import unicodedata
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import Select, and_, delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import ConflictError, NameTakenError, NotFoundError
from app.models import ChannelAccount, Membership
from app.models.channel_accounts import AccountState
from app.models.social_access import (
    AccessEventAction,
    AccessGroup,
    AccessGroupGrant,
    AccessGroupMember,
    SetPermission,
    SocialAccessEvent,
    SocialSet,
    SocialSetAccount,
)
from app.schemas.channel_accounts import ChannelAccountPage
from app.schemas.channel_capabilities import AccountCapabilityRead
from app.schemas.social_access import (
    AccessEventPage,
    AccessEventRead,
    AccessGroupCreate,
    AccessGroupDetail,
    AccessGroupPage,
    AccessGroupRead,
    AccessGroupUpdate,
    GroupGrantRead,
    GroupMemberRead,
    LimitName,
    Overage,
    SetAccountBinding,
    SocialLimits,
    SocialLimitsRead,
    SocialSetCreate,
    SocialSetPage,
    SocialSetRead,
    SocialSetUpdate,
    SocialUsage,
)
from app.services import account_access, channel_capabilities
from app.services.account_access import Overflow, is_admin, record_event, visible_accounts
from app.services.channel_accounts import to_read

MAX_GROUP_MEMBERS: Final = 500
MAX_GROUP_GRANTS: Final = 200


def _now() -> datetime:
    return datetime.now(UTC)


def name_key(name: str) -> str:
    # Identifier form for uniqueness: NFKC then casefold, so look-alikes collide (PY-120).
    return unicodedata.normalize("NFKC", name).casefold()


def _is_name_clash(exc: IntegrityError) -> bool:
    return "name_key" in str(exc.orig)


# ---- Social sets


def _set_counts() -> Select[SocialSet, int]:
    count = (
        select(func.count())
        .where(
            SocialSetAccount.tenant_id == SocialSet.tenant_id,
            SocialSetAccount.social_set_id == SocialSet.id,
        )
        .scalar_subquery()
    )
    return select(SocialSet, count)


def _set_read(row: SocialSet, count: int, permission: SetPermission | None) -> SocialSetRead:
    return SocialSetRead.model_validate(
        {
            "id": row.id,
            "name": row.name,
            "description": row.description,
            "account_count": count,
            "permission": permission,
            "created_by": row.created_by,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


async def _visible_set(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, *, lock: bool = False
) -> tuple[SocialSet, int]:
    """The set, if the caller is an admin or holds a grant on it; 404 otherwise (no probing)."""
    query = _set_counts().where(SocialSet.tenant_id == ctx.tenant_id, SocialSet.id == set_id)
    if not is_admin(ctx):
        permissions = await account_access.set_permissions(db, ctx.tenant_id, ctx.principal.sub)
        if set_id not in permissions:
            raise NotFoundError("Social set not found.")
    row = (await db.execute(query.with_for_update(of=SocialSet) if lock else query)).first()
    if row is None:
        raise NotFoundError("Social set not found.")
    return row[0], row[1]


async def list_sets(
    db: AsyncSession, ctx: TenantContext, *, after: UUID | None, limit: int
) -> SocialSetPage:
    permissions = await account_access.set_permissions(db, ctx.tenant_id, ctx.principal.sub)
    order = (SocialSet.name_key, SocialSet.id)
    query = _set_counts().where(SocialSet.tenant_id == ctx.tenant_id)
    if not is_admin(ctx):
        query = query.where(SocialSet.id.in_(list(permissions)))
    if after is not None:
        last, _ = await _visible_set(db, ctx, after)
        query = query.where(tuple_(*order) > tuple_(last.name_key, last.id))
    rows = (await db.execute(query.order_by(*order).limit(limit + 1))).all()
    items = [_set_read(s, n, permissions.get(s.id)) for s, n in rows[:limit]]
    return SocialSetPage(items=items, next_cursor=items[-1].id if len(rows) > limit else None)


async def get_set(db: AsyncSession, ctx: TenantContext, set_id: UUID) -> SocialSetRead:
    social_set, count = await _visible_set(db, ctx, set_id)
    permissions = await account_access.set_permissions(db, ctx.tenant_id, ctx.principal.sub)
    return _set_read(social_set, count, permissions.get(set_id))


async def create_set(db: AsyncSession, ctx: TenantContext, body: SocialSetCreate) -> SocialSetRead:
    """Create a set. Raises NameTakenError, or SocialLimitReachedError at max_social_sets."""
    await account_access.lock_capacity(db, ctx.tenant_id)
    limits = await account_access.entitlement(db, ctx.tenant_id)
    if limits is not None and limits.max_social_sets is not None:
        used = (
            await db.scalar(
                select(func.count())
                .select_from(SocialSet)
                .where(SocialSet.tenant_id == ctx.tenant_id)
            )
            or 0
        )
        if used + 1 > limits.max_social_sets:
            raise Overflow(LimitName.MAX_SOCIAL_SETS, limits.max_social_sets, used, 1).error()
    social_set = SocialSet(
        tenant_id=ctx.tenant_id,
        name=body.name,
        name_key=name_key(body.name),
        description=body.description,
        created_by=ctx.principal.sub,
    )
    db.add(social_set)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if _is_name_clash(exc):
            raise NameTakenError(details={"name": body.name}) from None
        raise
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.SET_CREATED,
        actor=ctx.principal.sub,
        social_set_id=social_set.id,
        details={"name": social_set.name},
    )
    await db.commit()
    await db.refresh(social_set)
    return _set_read(social_set, 0, None)


async def update_set(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, body: SocialSetUpdate
) -> SocialSetRead:
    social_set, count = await _visible_set(db, ctx, set_id, lock=True)
    changes = body.model_dump(exclude_unset=True)
    before = {"name": social_set.name, "description": social_set.description}
    if "name" in changes:
        social_set.name = changes["name"]
        social_set.name_key = name_key(changes["name"])
    if "description" in changes:
        social_set.description = changes["description"]
    social_set.updated_at = _now()
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if _is_name_clash(exc):
            raise NameTakenError(details={"name": changes["name"]}) from None
        raise
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.SET_UPDATED,
        actor=ctx.principal.sub,
        social_set_id=set_id,
        details={"before": before, "after": changes},
    )
    await db.commit()
    permissions = await account_access.set_permissions(db, ctx.tenant_id, ctx.principal.sub)
    return _set_read(social_set, count, permissions.get(set_id))


async def list_set_accounts(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, *, after: UUID | None, limit: int
) -> ChannelAccountPage:
    await _visible_set(db, ctx, set_id)
    order = (ChannelAccount.channel, ChannelAccount.name, ChannelAccount.id)
    query = (
        select(ChannelAccount)
        .join(
            SocialSetAccount,
            and_(
                SocialSetAccount.tenant_id == ChannelAccount.tenant_id,
                SocialSetAccount.account_id == ChannelAccount.id,
            ),
        )
        .where(ChannelAccount.tenant_id == ctx.tenant_id, SocialSetAccount.social_set_id == set_id)
    )
    if after is not None:
        last = await db.scalar(query.where(ChannelAccount.id == after))
        if last is None:
            raise NotFoundError("Account not found.")
        query = query.where(tuple_(*order) > tuple_(last.channel, last.name, last.id))
    rows = list(await db.scalars(query.order_by(*order).limit(limit + 1)))
    items = [to_read(row) for row in rows[:limit]]
    return ChannelAccountPage(items=items, next_cursor=items[-1].id if len(rows) > limit else None)


async def _tenant_account(db: AsyncSession, ctx: TenantContext, account_id: UUID) -> None:
    found = await db.scalar(
        select(ChannelAccount.id).where(
            ChannelAccount.tenant_id == ctx.tenant_id, ChannelAccount.id == account_id
        )
    )
    if found is None:
        raise NotFoundError("Account not found.")


async def add_account(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, account_id: UUID
) -> SetAccountBinding:
    """Put an account in a set, moving it out of its current set. Idempotent.

    Raises:
        NotFoundError: the set or account is not in the caller's tenant.
        SocialLimitReachedError: the set is at max_accounts_per_set.
    """
    await _visible_set(db, ctx, set_id)
    await _tenant_account(db, ctx, account_id)
    await account_access.lock_capacity(db, ctx.tenant_id)
    binding = await db.scalar(
        select(SocialSetAccount)
        .where(
            SocialSetAccount.tenant_id == ctx.tenant_id,
            SocialSetAccount.account_id == account_id,
        )
        .with_for_update()
    )
    if binding is not None and binding.social_set_id == set_id:
        unchanged = SetAccountBinding(
            social_set_id=set_id,
            account_id=account_id,
            moved_from=None,
            added_by=binding.added_by,
            added_at=binding.added_at,
        )
        await db.rollback()
        return unchanged
    await _check_set_room(db, ctx, set_id)
    moved_from = binding.social_set_id if binding is not None else None
    now = _now()
    if binding is None:
        binding = SocialSetAccount(
            tenant_id=ctx.tenant_id,
            account_id=account_id,
            social_set_id=set_id,
            added_by=ctx.principal.sub,
            added_at=now,
        )
        db.add(binding)
    else:
        binding.social_set_id = set_id
        binding.added_by = ctx.principal.sub
        binding.added_at = now
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.ACCOUNT_MOVED
        if moved_from is not None
        else AccessEventAction.ACCOUNT_ADDED,
        actor=ctx.principal.sub,
        account_id=account_id,
        social_set_id=set_id,
        details={} if moved_from is None else {"from_social_set_id": str(moved_from)},
    )
    await db.commit()
    return SetAccountBinding(
        social_set_id=set_id,
        account_id=account_id,
        moved_from=moved_from,
        added_by=ctx.principal.sub,
        added_at=now,
    )


async def _check_set_room(db: AsyncSession, ctx: TenantContext, set_id: UUID) -> None:
    limits = await account_access.entitlement(db, ctx.tenant_id)
    if limits is None or limits.max_accounts_per_set is None:
        return
    used = (
        await db.scalar(
            select(func.count())
            .select_from(SocialSetAccount)
            .where(
                SocialSetAccount.tenant_id == ctx.tenant_id,
                SocialSetAccount.social_set_id == set_id,
            )
        )
        or 0
    )
    if used + 1 > limits.max_accounts_per_set:
        raise Overflow(
            LimitName.MAX_ACCOUNTS_PER_SET, limits.max_accounts_per_set, used, 1, set_id
        ).error()


async def remove_account(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, account_id: UUID
) -> None:
    """Take an account out of a set. The account itself stays connected and keeps its history."""
    await _visible_set(db, ctx, set_id)
    removed = await db.execute(
        delete(SocialSetAccount)
        .where(
            SocialSetAccount.tenant_id == ctx.tenant_id,
            SocialSetAccount.social_set_id == set_id,
            SocialSetAccount.account_id == account_id,
        )
        .returning(SocialSetAccount.account_id)
    )
    if removed.first() is None:
        raise NotFoundError("That account is not in this social set.")
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.ACCOUNT_REMOVED,
        actor=ctx.principal.sub,
        account_id=account_id,
        social_set_id=set_id,
    )
    await db.commit()


# ---- Access groups


def _group_counts() -> Select[AccessGroup, int, int]:
    members = (
        select(func.count())
        .where(
            AccessGroupMember.tenant_id == AccessGroup.tenant_id,
            AccessGroupMember.group_id == AccessGroup.id,
        )
        .scalar_subquery()
    )
    grants = (
        select(func.count())
        .where(
            AccessGroupGrant.tenant_id == AccessGroup.tenant_id,
            AccessGroupGrant.group_id == AccessGroup.id,
        )
        .scalar_subquery()
    )
    return select(AccessGroup, members, grants)


def _group_read(group: AccessGroup, members: int, grants: int) -> AccessGroupRead:
    return AccessGroupRead(
        id=group.id,
        name=group.name,
        description=group.description,
        member_count=members,
        grant_count=grants,
        created_by=group.created_by,
        created_at=group.created_at,
        updated_at=group.updated_at,
    )


async def _group(
    db: AsyncSession, ctx: TenantContext, group_id: UUID, *, lock: bool = False
) -> tuple[AccessGroup, int, int]:
    query = _group_counts().where(
        AccessGroup.tenant_id == ctx.tenant_id, AccessGroup.id == group_id
    )
    row = (await db.execute(query.with_for_update(of=AccessGroup) if lock else query)).first()
    if row is None:
        raise NotFoundError("Access group not found.")
    return row[0], row[1], row[2]


async def list_groups(
    db: AsyncSession, ctx: TenantContext, *, after: UUID | None, limit: int
) -> AccessGroupPage:
    order = (AccessGroup.name_key, AccessGroup.id)
    query = _group_counts().where(AccessGroup.tenant_id == ctx.tenant_id)
    if after is not None:
        last, _, _ = await _group(db, ctx, after)
        query = query.where(tuple_(*order) > tuple_(last.name_key, last.id))
    rows = (await db.execute(query.order_by(*order).limit(limit + 1))).all()
    items = [_group_read(g, m, n) for g, m, n in rows[:limit]]
    return AccessGroupPage(items=items, next_cursor=items[-1].id if len(rows) > limit else None)


async def get_group(db: AsyncSession, ctx: TenantContext, group_id: UUID) -> AccessGroupDetail:
    group, member_count, grant_count = await _group(db, ctx, group_id)
    members = await db.execute(
        select(AccessGroupMember, Membership.display_name)
        .join(
            Membership,
            and_(
                Membership.tenant_id == AccessGroupMember.tenant_id,
                Membership.user_sub == AccessGroupMember.user_sub,
            ),
        )
        .where(AccessGroupMember.tenant_id == ctx.tenant_id, AccessGroupMember.group_id == group_id)
        .order_by(AccessGroupMember.user_sub)
        .limit(MAX_GROUP_MEMBERS)
    )
    grants = await db.execute(
        select(AccessGroupGrant, SocialSet.name)
        .join(
            SocialSet,
            and_(
                SocialSet.tenant_id == AccessGroupGrant.tenant_id,
                SocialSet.id == AccessGroupGrant.social_set_id,
            ),
        )
        .where(AccessGroupGrant.tenant_id == ctx.tenant_id, AccessGroupGrant.group_id == group_id)
        .order_by(SocialSet.name_key)
        .limit(MAX_GROUP_GRANTS)
    )
    return AccessGroupDetail(
        **_group_read(group, member_count, grant_count).model_dump(),
        members=[
            GroupMemberRead(
                user_sub=member.user_sub,
                display_name=display_name,
                added_by=member.added_by,
                added_at=member.added_at,
            )
            for member, display_name in members
        ],
        grants=[
            GroupGrantRead(
                social_set_id=grant.social_set_id,
                social_set_name=set_name,
                permission=grant.permission,
                granted_by=grant.granted_by,
                granted_at=grant.granted_at,
            )
            for grant, set_name in grants
        ],
    )


async def create_group(
    db: AsyncSession, ctx: TenantContext, body: AccessGroupCreate
) -> AccessGroupRead:
    group = AccessGroup(
        tenant_id=ctx.tenant_id,
        name=body.name,
        name_key=name_key(body.name),
        description=body.description,
        created_by=ctx.principal.sub,
    )
    db.add(group)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if _is_name_clash(exc):
            raise NameTakenError(details={"name": body.name}) from None
        raise
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.GROUP_CREATED,
        actor=ctx.principal.sub,
        group_id=group.id,
        details={"name": group.name},
    )
    await db.commit()
    await db.refresh(group)
    return _group_read(group, 0, 0)


async def update_group(
    db: AsyncSession, ctx: TenantContext, group_id: UUID, body: AccessGroupUpdate
) -> AccessGroupRead:
    group, members, grants = await _group(db, ctx, group_id, lock=True)
    changes = body.model_dump(exclude_unset=True)
    before = {"name": group.name, "description": group.description}
    if "name" in changes:
        group.name = changes["name"]
        group.name_key = name_key(changes["name"])
    if "description" in changes:
        group.description = changes["description"]
    group.updated_at = _now()
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if _is_name_clash(exc):
            raise NameTakenError(details={"name": changes["name"]}) from None
        raise
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.GROUP_UPDATED,
        actor=ctx.principal.sub,
        group_id=group_id,
        details={"before": before, "after": changes},
    )
    await db.commit()
    return _group_read(group, members, grants)


async def add_member(
    db: AsyncSession, ctx: TenantContext, group_id: UUID, user_sub: str
) -> GroupMemberRead:
    """Add an active member of this tenant to the group. Idempotent.

    A group never adds roles, studies or tenants: what the member may do is still decided by
    their own membership (checked again at dispatch).
    """
    _, member_count, _ = await _group(db, ctx, group_id, lock=True)
    display_name = await db.scalar(
        select(func.coalesce(Membership.display_name, "")).where(
            Membership.tenant_id == ctx.tenant_id,
            Membership.user_sub == user_sub,
            Membership.is_active.is_(True),
        )
    )
    if display_name is None:
        raise NotFoundError("No active member of this tenant has that id.")
    if member_count >= MAX_GROUP_MEMBERS:
        raise ConflictError(f"An access group has at most {MAX_GROUP_MEMBERS} members.")
    now = _now()
    inserted = await db.execute(
        pg_insert(AccessGroupMember)
        .values(
            tenant_id=ctx.tenant_id,
            group_id=group_id,
            user_sub=user_sub,
            added_by=ctx.principal.sub,
            added_at=now,
        )
        .on_conflict_do_nothing()
        .returning(AccessGroupMember.added_at)
    )
    if inserted.first() is not None:
        await record_event(
            db,
            ctx.tenant_id,
            AccessEventAction.MEMBER_ADDED,
            actor=ctx.principal.sub,
            group_id=group_id,
            subject_sub=user_sub,
        )
    member = (
        await db.scalars(
            select(AccessGroupMember).where(
                AccessGroupMember.tenant_id == ctx.tenant_id,
                AccessGroupMember.group_id == group_id,
                AccessGroupMember.user_sub == user_sub,
            )
        )
    ).one()
    await db.commit()
    return GroupMemberRead(
        user_sub=user_sub,
        display_name=display_name or None,
        added_by=member.added_by,
        added_at=member.added_at,
    )


async def remove_member(
    db: AsyncSession, ctx: TenantContext, group_id: UUID, user_sub: str
) -> None:
    await _group(db, ctx, group_id)
    removed = await db.execute(
        delete(AccessGroupMember)
        .where(
            AccessGroupMember.tenant_id == ctx.tenant_id,
            AccessGroupMember.group_id == group_id,
            AccessGroupMember.user_sub == user_sub,
        )
        .returning(AccessGroupMember.user_sub)
    )
    if removed.first() is None:
        raise NotFoundError("That user is not in this access group.")
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.MEMBER_REMOVED,
        actor=ctx.principal.sub,
        group_id=group_id,
        subject_sub=user_sub,
    )
    await db.commit()


async def set_grant(
    db: AsyncSession,
    ctx: TenantContext,
    group_id: UUID,
    set_id: UUID,
    permission: SetPermission,
) -> GroupGrantRead:
    """Give the group VIEW or PUBLISH on the set, replacing any earlier permission."""
    _, _, grant_count = await _group(db, ctx, group_id, lock=True)
    social_set, _ = await _visible_set(db, ctx, set_id)
    existing = await db.scalar(
        select(AccessGroupGrant.permission).where(
            AccessGroupGrant.tenant_id == ctx.tenant_id,
            AccessGroupGrant.group_id == group_id,
            AccessGroupGrant.social_set_id == set_id,
        )
    )
    if existing is None and grant_count >= MAX_GROUP_GRANTS:
        raise ConflictError(f"An access group has at most {MAX_GROUP_GRANTS} grants.")
    now = _now()
    upsert = pg_insert(AccessGroupGrant).values(
        tenant_id=ctx.tenant_id,
        group_id=group_id,
        social_set_id=set_id,
        permission=permission,
        granted_by=ctx.principal.sub,
        granted_at=now,
    )
    await db.execute(
        upsert.on_conflict_do_update(
            index_elements=["tenant_id", "group_id", "social_set_id"],
            set_={
                "permission": upsert.excluded.permission,
                "granted_by": upsert.excluded.granted_by,
                "granted_at": upsert.excluded.granted_at,
            },
        )
    )
    if existing != permission:
        await record_event(
            db,
            ctx.tenant_id,
            AccessEventAction.GRANT_SET,
            actor=ctx.principal.sub,
            group_id=group_id,
            social_set_id=set_id,
            details={
                "permission": permission.value,
                "previous": existing.value if existing is not None else None,
            },
        )
    await db.commit()
    return GroupGrantRead(
        social_set_id=set_id,
        social_set_name=social_set.name,
        permission=permission,
        granted_by=ctx.principal.sub,
        granted_at=now,
    )


async def remove_grant(db: AsyncSession, ctx: TenantContext, group_id: UUID, set_id: UUID) -> None:
    await _group(db, ctx, group_id)
    removed = await db.execute(
        delete(AccessGroupGrant)
        .where(
            AccessGroupGrant.tenant_id == ctx.tenant_id,
            AccessGroupGrant.group_id == group_id,
            AccessGroupGrant.social_set_id == set_id,
        )
        .returning(AccessGroupGrant.permission)
    )
    previous = removed.scalar_one_or_none()
    if previous is None:
        raise NotFoundError("This access group has no grant on that social set.")
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.GRANT_REMOVED,
        actor=ctx.principal.sub,
        group_id=group_id,
        social_set_id=set_id,
        details={"previous": previous.value},
    )
    await db.commit()


# ---- Limits and history


async def get_limits(db: AsyncSession, ctx: TenantContext) -> SocialLimitsRead:
    """Configured limits, current usage, and every limit the tenant is over (nothing deleted)."""
    limits = await account_access.entitlement(db, ctx.tenant_id)
    connected = (
        await db.scalar(
            select(func.count())
            .select_from(ChannelAccount)
            .where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.state != AccountState.DISCONNECTED,
            )
        )
        or 0
    )
    sets = (
        await db.scalar(
            select(func.count()).select_from(SocialSet).where(SocialSet.tenant_id == ctx.tenant_id)
        )
        or 0
    )
    configured = SocialLimits(
        max_connected_accounts=limits.max_connected_accounts if limits else None,
        max_social_sets=limits.max_social_sets if limits else None,
        max_accounts_per_set=limits.max_accounts_per_set if limits else None,
    )
    overages: list[Overage] = []
    for name, cap, used in (
        (LimitName.MAX_CONNECTED_ACCOUNTS, configured.max_connected_accounts, connected),
        (LimitName.MAX_SOCIAL_SETS, configured.max_social_sets, sets),
    ):
        if cap is not None and used > cap:
            overages.append(_overage(name, cap, used, None))
    if configured.max_accounts_per_set is not None:
        overages.extend(await _set_overages(db, ctx, configured.max_accounts_per_set))
    return SocialLimitsRead(
        limits=configured,
        usage=SocialUsage(connected_accounts=connected, social_sets=sets),
        overages=overages,
    )


def _overage(name: LimitName, cap: int, used: int, set_id: UUID | None) -> Overage:
    return Overage(
        limit=name,
        configured=cap,
        used=used,
        over_by=used - cap,
        social_set_id=set_id,
        remedy=account_access.REMEDIES[name],
    )


async def _set_overages(db: AsyncSession, ctx: TenantContext, cap: int) -> list[Overage]:
    counts = await db.execute(
        select(SocialSetAccount.social_set_id, func.count())
        .where(SocialSetAccount.tenant_id == ctx.tenant_id)
        .group_by(SocialSetAccount.social_set_id)
        .having(func.count() > cap)
        .order_by(SocialSetAccount.social_set_id)
    )
    return [_overage(LimitName.MAX_ACCOUNTS_PER_SET, cap, used, set_id) for set_id, used in counts]


async def list_events(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    account_id: UUID | None,
    social_set_id: UUID | None,
    group_id: UUID | None,
    after: UUID | None,
    limit: int,
) -> AccessEventPage:
    query = select(SocialAccessEvent).where(SocialAccessEvent.tenant_id == ctx.tenant_id)
    if account_id is not None:
        query = query.where(SocialAccessEvent.account_id == account_id)
    if social_set_id is not None:
        query = query.where(SocialAccessEvent.social_set_id == social_set_id)
    if group_id is not None:
        query = query.where(SocialAccessEvent.group_id == group_id)
    order = (SocialAccessEvent.occurred_at, SocialAccessEvent.id)
    if after is not None:
        last = await db.scalar(query.where(SocialAccessEvent.id == after))
        if last is None:
            raise NotFoundError("Unknown cursor.")
        query = query.where(tuple_(*order) < tuple_(last.occurred_at, last.id))
    rows = list(
        await db.scalars(query.order_by(*(column.desc() for column in order)).limit(limit + 1))
    )
    items = [AccessEventRead.model_validate(row) for row in rows[:limit]]
    return AccessEventPage(items=items, next_cursor=items[-1].id if len(rows) > limit else None)


async def account_capabilities(
    db: AsyncSession, ctx: TenantContext, account_id: UUID
) -> AccountCapabilityRead:
    """The account's network record joined with its state: what it can publish now and why."""
    row = (
        await db.execute(
            select(ChannelAccount, SocialSetAccount.social_set_id)
            .outerjoin(
                SocialSetAccount,
                and_(
                    SocialSetAccount.tenant_id == ChannelAccount.tenant_id,
                    SocialSetAccount.account_id == ChannelAccount.id,
                ),
            )
            .where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.id == account_id,
                visible_accounts(ctx),
            )
        )
    ).first()
    record = None if row is None else channel_capabilities.capability_record(row[0].channel)
    if row is None or record is None:
        raise NotFoundError("Account not found.")
    account, set_id = row[0], row[1]
    available = channel_capabilities.availability(account.state, record)
    types = channel_capabilities.publishable_types(account.state, record)
    return AccountCapabilityRead(
        account_id=account.id,
        network=record.network,
        account_state=account.state,
        availability=available,
        connection_state=channel_capabilities.connection_state(account.state, record),
        can_publish=bool(types),
        publishing_available=channel_capabilities.publishing_available(account.state, record),
        granted_scopes=sorted(account.granted_scopes),
        missing_permissions=list(account.missing_permissions),
        capability_version=record.version,
        connected_under_version=account.capability_version,
        capability_stale=account.capability_version != record.version,
        social_set_id=set_id,
        publishable_content_types=types,
        record=record,
    )
