"""The tenant's people by name.

lookup answers any member: it names the ids a screen shows (who submitted, created, approved or
changed something), and only within the caller's tenant, so an id from elsewhere comes back with
no name. members lists the tenant's memberships for admins, in name order, with a
search on the name or the id.
"""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Role, TenantContext
from app.models import Membership
from app.schemas.members import MemberLookupRead, MemberName, MemberPage, MemberRead
from app.services import tenancy


async def lookup(db: AsyncSession, ctx: TenantContext, user_subs: list[str]) -> MemberLookupRead:
    distinct = list(dict.fromkeys(user_subs))
    names = await tenancy.display_names(db, ctx, set(distinct))
    return MemberLookupRead(
        items=[MemberName(user_sub=sub, display_name=names.get(sub)) for sub in distinct]
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def members(
    db: AsyncSession, ctx: TenantContext, *, q: str | None, page: int, page_size: int
) -> MemberPage:
    where = [Membership.tenant_id == ctx.tenant_id]
    term = (q or "").strip()
    if term:
        pattern = f"%{_escape_like(term)}%"
        where.append(
            or_(
                Membership.display_name.ilike(pattern, escape="\\"),
                Membership.user_sub.ilike(pattern, escape="\\"),
            )
        )
    total = await db.scalar(select(func.count()).select_from(Membership).where(*where)) or 0
    rows = await db.scalars(
        select(Membership)
        .where(*where)
        # Named people first, by name, then the rest by id: a stable order across pages.
        .order_by(
            Membership.display_name.is_(None),
            func.lower(Membership.display_name),
            Membership.user_sub,
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return MemberPage(
        items=[
            MemberRead(
                user_sub=row.user_sub,
                display_name=row.display_name,
                roles=[Role(role) for role in row.roles if role in Role.__members__.values()],
                is_active=row.is_active,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )
