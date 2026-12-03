"""Who may see and use which connected account, and the tenant limits on adding more (NRC-31).

Every channel's connect and listing code calls into this module, so it must not import any
channel service (app/services/channel_accounts.py imports it).

Visibility: admins (membership:manage) see every account in their tenant. Other members see the
accounts of social sets granted to one of their access groups, plus accounts not yet in any set
(as NRC-13 lists them). Publishing always needs a PUBLISH grant on the account's set (see
app/services/dispatch_gate.py), so an account outside every set can be seen but not used.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, insert, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.access import Capability, TenantContext
from app.core.errors import SocialLimitReachedError
from app.models import ChannelAccount
from app.models.channel_accounts import AccountState
from app.models.social_access import (
    AccessEventAction,
    AccessGroupGrant,
    AccessGroupMember,
    SetPermission,
    SocialAccessEvent,
    SocialEntitlement,
    SocialSetAccount,
)
from app.schemas.social_access import LimitName

# First key of the transaction-scoped advisory lock that serializes limit checks per tenant.
# Any constant works as long as no other feature uses it; "NRC31" in ASCII.
_CAPACITY_LOCK_NAMESPACE: Final = 0x4E524333
PERMISSION_RANK: Final[Mapping[SetPermission, int]] = MappingProxyType(
    {SetPermission.VIEW: 1, SetPermission.PUBLISH: 2}
)
REMEDIES: Final[Mapping[LimitName, str]] = MappingProxyType(
    {
        LimitName.MAX_CONNECTED_ACCOUNTS: "Disconnect an account you no longer use, or ask your "
        "account manager to raise the connected-account limit.",
        LimitName.MAX_SOCIAL_SETS: "Reuse an existing social set, or ask your account manager "
        "to raise the social-set limit.",
        LimitName.MAX_ACCOUNTS_PER_SET: "Move an account to another set, or ask your account "
        "manager to raise the per-set limit.",
    }
)


def is_admin(ctx: TenantContext) -> bool:
    return Capability.MEMBERSHIP_MANAGE in ctx.capabilities


def _grants_for(user_sub: str) -> ColumnElement[bool]:
    # Join condition: grants that reach user_sub through one of their groups.
    return and_(
        AccessGroupMember.tenant_id == AccessGroupGrant.tenant_id,
        AccessGroupMember.group_id == AccessGroupGrant.group_id,
        AccessGroupMember.user_sub == user_sub,
    )


def visible_accounts(ctx: TenantContext) -> ColumnElement[bool]:
    """Filter on ChannelAccount rows: the ones this caller may see (tenant filter not included)."""
    if is_admin(ctx):
        return true()
    # An alias, and correlation to ChannelAccount only, so callers may also join the bindings.
    bound = aliased(SocialSetAccount)
    binding = (
        select(bound.account_id)
        .where(bound.tenant_id == ChannelAccount.tenant_id, bound.account_id == ChannelAccount.id)
        .correlate(ChannelAccount)
    )
    granted = binding.join(
        AccessGroupGrant,
        and_(
            AccessGroupGrant.tenant_id == bound.tenant_id,
            AccessGroupGrant.social_set_id == bound.social_set_id,
        ),
    ).join(AccessGroupMember, _grants_for(ctx.principal.sub))
    return or_(~binding.exists(), granted.exists())


async def set_permissions(
    db: AsyncSession, tenant_id: UUID, user_sub: str
) -> dict[UUID, SetPermission]:
    """The strongest permission user_sub holds on each social set, through any of their groups."""
    rows = await db.execute(
        select(AccessGroupGrant.social_set_id, AccessGroupGrant.permission)
        .join(AccessGroupMember, _grants_for(user_sub))
        .where(AccessGroupGrant.tenant_id == tenant_id)
    )
    best: dict[UUID, SetPermission] = {}
    for set_id, permission in rows:
        current = best.get(set_id)
        if current is None or PERMISSION_RANK[permission] > PERMISSION_RANK[current]:
            best[set_id] = permission
    return best


async def record_event(
    db: AsyncSession,
    tenant_id: UUID,
    action: AccessEventAction,
    *,
    actor: str | None,
    account_id: UUID | None = None,
    social_set_id: UUID | None = None,
    group_id: UUID | None = None,
    subject_sub: str | None = None,
    details: Mapping[str, object] | None = None,
) -> None:
    # The id is given so the insert needs no RETURNING: the worker role may write history but
    # not read it.
    await db.execute(
        insert(SocialAccessEvent).values(
            id=uuid4(),
            tenant_id=tenant_id,
            actor=actor,
            action=action,
            account_id=account_id,
            social_set_id=social_set_id,
            group_id=group_id,
            subject_sub=subject_sub,
            details=dict(details or {}),
        )
    )


async def lock_capacity(db: AsyncSession, tenant_id: UUID) -> None:
    """Serialize limit checks for one tenant until the transaction ends.

    Two requests that each see room for one more cannot both add it: the second waits here and
    then counts the first one's committed row. An advisory lock works whether or not the tenant
    has an entitlement row, and needs no UPDATE privilege.
    """
    await db.execute(
        select(func.pg_advisory_xact_lock(_CAPACITY_LOCK_NAMESPACE, func.hashtext(str(tenant_id))))
    )


async def entitlement(db: AsyncSession, tenant_id: UUID) -> SocialEntitlement | None:
    return await db.get(SocialEntitlement, tenant_id)


@dataclass(frozen=True, slots=True)
class Overflow:
    limit: LimitName
    configured: int
    used: int
    requested: int
    social_set_id: UUID | None = None

    def error(self) -> SocialLimitReachedError:
        details: dict[str, object] = {
            "limit": self.limit.value,
            "configured": self.configured,
            "used": self.used,
            "requested": self.requested,
            "remedy": REMEDIES[self.limit],
        }
        if self.social_set_id is not None:
            details["social_set_id"] = str(self.social_set_id)
        return SocialLimitReachedError(
            f"The tenant may have at most {self.configured} ({self.limit.value}).",
            details=details,
        )


async def connection_overflow(
    db: AsyncSession, tenant_id: UUID, accounts: Collection[tuple[str, str]]
) -> Overflow | None:
    """Whether connecting these (channel, provider_account_id) pairs would pass the limit.

    Takes the capacity lock: call it as late as possible, after any provider calls. Accounts
    already connected (any state but DISCONNECTED) do not count again.
    """
    await lock_capacity(db, tenant_id)
    limits = await entitlement(db, tenant_id)
    if limits is None or limits.max_connected_accounts is None or not accounts:
        return None
    active = (ChannelAccount.tenant_id == tenant_id) & (
        ChannelAccount.state != AccountState.DISCONNECTED
    )
    used = await db.scalar(select(func.count()).select_from(ChannelAccount).where(active)) or 0
    already = (
        await db.scalar(
            select(func.count())
            .select_from(ChannelAccount)
            .where(
                active,
                tuple_(ChannelAccount.channel, ChannelAccount.provider_account_id).in_(
                    list(accounts)
                ),
            )
        )
        or 0
    )
    requested = len(set(accounts)) - already
    if used + requested <= limits.max_connected_accounts:
        return None
    return Overflow(
        LimitName.MAX_CONNECTED_ACCOUNTS, limits.max_connected_accounts, used, requested
    )


async def ensure_connection_capacity(
    db: AsyncSession, tenant_id: UUID, accounts: Collection[tuple[str, str]]
) -> None:
    """Raise SocialLimitReachedError (409) when connecting these accounts passes the limit.

    Every channel's bind step calls this right before it creates or revives account rows.
    """
    overflow = await connection_overflow(db, tenant_id, accounts)
    if overflow is not None:
        raise overflow.error()
