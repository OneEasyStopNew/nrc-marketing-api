"""Give a tenant its first social set, access group and grant, without the web screen (NRC-59).

Usage (runs as the database owner, MIGRATION_DATABASE_URL; from the image as a one-off job):
    python -m scripts.first_social_set --tenant-id <tenant-uuid> --by <operator> \
        --set-name "NRC Pages" --group-name "NRC Marketing" \
        --all-accounts --member <cognito-sub> [--member <cognito-sub> ...] [--permission publish]

    --account <channel-account-uuid> (repeatable) instead of --all-accounts picks the accounts.

What it does, through the same service code the API runs (so limits, audit events and checks
are the API's):
- finds the set and the group by name, or creates them (names are compared like the API does,
  ignoring case and spacing);
- puts each account in the set (an account already in another set moves, as in the API);
- adds each member to the group (only active members of the tenant can be added);
- gives the group the permission on the set.

Running it again with the same arguments changes nothing. --all-accounts takes every account of
the tenant that is in no set yet and not disconnected. It prints what it did as JSON; nothing
secret is printed or logged.
"""

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.access import Role, TenantContext, capabilities_for
from app.auth.tokens import Principal
from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import AccessGroup, ChannelAccount, SocialSet, SocialSetAccount, Tenant
from app.models.channel_accounts import AccountState
from app.models.social_access import SetPermission
from app.schemas.social_access import AccessGroupCreate, SocialSetCreate
from app.services import social_sets


class UnknownTenantError(LookupError):
    pass


@dataclass
class Outcome:
    social_set_id: UUID
    set_created: bool
    group_id: UUID
    group_created: bool
    accounts: list[UUID] = field(default_factory=list)
    members: list[str] = field(default_factory=list)
    permission: str = SetPermission.PUBLISH.value

    def as_json(self) -> dict[str, object]:
        return {
            "social_set_id": str(self.social_set_id),
            "set_created": self.set_created,
            "group_id": str(self.group_id),
            "group_created": self.group_created,
            "accounts": [str(account) for account in self.accounts],
            "members": self.members,
            "permission": self.permission,
        }


def operator_context(tenant_id: UUID, by: str) -> TenantContext:
    """An admin context for the operator: created_by and the audit events say ops:<by>."""
    return TenantContext(
        tenant_id=tenant_id,
        principal=Principal(sub=f"ops:{by}", username=by, scopes=frozenset()),
        roles=frozenset({Role.ADMIN}),
        capabilities=capabilities_for([Role.ADMIN]),
        study_ids=frozenset(),
    )


async def _set_named(db: AsyncSession, tenant_id: UUID, name: str) -> UUID | None:
    found: UUID | None = await db.scalar(
        select(SocialSet.id).where(
            SocialSet.tenant_id == tenant_id, SocialSet.name_key == social_sets.name_key(name)
        )
    )
    return found


async def _group_named(db: AsyncSession, tenant_id: UUID, name: str) -> UUID | None:
    found: UUID | None = await db.scalar(
        select(AccessGroup.id).where(
            AccessGroup.tenant_id == tenant_id,
            AccessGroup.name_key == social_sets.name_key(name),
        )
    )
    return found


async def unassigned_accounts(db: AsyncSession, tenant_id: UUID) -> list[UUID]:
    """The tenant's accounts that are in no set yet and not disconnected, oldest first."""
    rows = await db.scalars(
        select(ChannelAccount.id)
        .where(
            ChannelAccount.tenant_id == tenant_id,
            ChannelAccount.state != AccountState.DISCONNECTED,
            ~select(SocialSetAccount.account_id)
            .where(
                SocialSetAccount.tenant_id == ChannelAccount.tenant_id,
                SocialSetAccount.account_id == ChannelAccount.id,
            )
            .exists(),
        )
        .order_by(ChannelAccount.connected_at, ChannelAccount.id)
    )
    return list(rows)


async def first_social_set(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    by: str,
    set_name: str,
    group_name: str,
    accounts: Sequence[UUID] | None,
    members: Sequence[str],
    permission: SetPermission = SetPermission.PUBLISH,
) -> Outcome:
    """Create (or find) the set and group, bind the accounts and members, grant the permission.

    accounts None: every account of the tenant in no set yet.

    Raises:
        UnknownTenantError: no tenant has this ID.
        NotFoundError: an account or member is not in this tenant (from the service code).
        SocialLimitReachedError: the tenant's limits refuse another set or account.
    """
    if await db.get(Tenant, tenant_id) is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    ctx = operator_context(tenant_id, by)
    # Validated and normalised exactly as the API takes them, then looked up the same way.
    set_body = SocialSetCreate(name=set_name)
    group_body = AccessGroupCreate(name=group_name)

    set_id = await _set_named(db, tenant_id, set_body.name)
    set_created = set_id is None
    if set_id is None:
        set_id = (await social_sets.create_set(db, ctx, set_body)).id
    group_id = await _group_named(db, tenant_id, group_body.name)
    group_created = group_id is None
    if group_id is None:
        group_id = (await social_sets.create_group(db, ctx, group_body)).id

    picked = list(accounts) if accounts is not None else await unassigned_accounts(db, tenant_id)
    for account_id in picked:
        await social_sets.add_account(db, ctx, set_id, account_id)
    for member in members:
        await social_sets.add_member(db, ctx, group_id, member)
    await social_sets.set_grant(db, ctx, group_id, set_id, permission)
    return Outcome(
        social_set_id=set_id,
        set_created=set_created,
        group_id=group_id,
        group_created=group_created,
        accounts=picked,
        members=list(members),
        permission=permission.value,
    )


async def _run(args: argparse.Namespace) -> Outcome:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            outcome = await first_social_set(
                db,
                args.tenant_id,
                by=args.by,
                set_name=args.set_name,
                group_name=args.group_name,
                accounts=None if args.all_accounts else args.account,
                members=args.member,
                permission=SetPermission(args.permission),
            )
            await db.commit()
    finally:
        await engine.dispose()
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--by", required=True, help="Who runs it (kept as ops:<by>).")
    parser.add_argument("--set-name", required=True)
    parser.add_argument("--group-name", required=True)
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--all-accounts", action="store_true", help="Accounts in no set yet.")
    which.add_argument("--account", type=UUID, action="append", default=None)
    parser.add_argument("--member", action="append", default=[], help="Cognito sub; repeat.")
    parser.add_argument(
        "--permission", choices=[p.value for p in SetPermission], default=SetPermission.PUBLISH
    )
    args = parser.parse_args()
    try:
        outcome = asyncio.run(_run(args))
    except UnknownTenantError as err:
        parser.error(str(err))
    print(json.dumps({"tenant_id": str(args.tenant_id), **outcome.as_json()}, indent=2))


if __name__ == "__main__":
    main()
