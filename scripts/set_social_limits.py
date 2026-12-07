"""Set a tenant's social limits (NRC-31): connected accounts, social sets, accounts per set.

Usage (runs as the database owner, MIGRATION_DATABASE_URL):
    uv run python -m scripts.set_social_limits --tenant-id <tenant-uuid> --by <operator> \
        --max-connected-accounts 10 --max-social-sets 3 --max-accounts-per-set none

Only the limits given change; "none" removes a limit. Lowering a limit never deletes
accounts, sets, posts or history: the API reports the overage and refuses new additions. There
is no purchase or upgrade flow; an operator runs this after the commercial change is agreed.
"""

import argparse
import asyncio
import json
from collections.abc import Mapping
from typing import Final
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import SocialEntitlement, Tenant

LIMITS: Final = ("max_connected_accounts", "max_social_sets", "max_accounts_per_set")
NO_LIMIT: Final = "none"


class UnknownTenantError(LookupError):
    pass


def parse_limit(value: str) -> int | None:
    # A non-negative whole number, or "none" for no limit.
    if value.strip().casefold() == NO_LIMIT:
        return None
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a whole number or 'none', got {value!r}"
        ) from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"a limit cannot be negative, got {number}")
    return number


async def set_social_limits(
    db: AsyncSession, tenant_id: UUID, changes: Mapping[str, int | None], *, updated_by: str
) -> SocialEntitlement:
    """Upsert the given limits for the tenant; limits not in ``changes`` keep their value.

    Raises:
        UnknownTenantError: no tenant has this ID.
    """
    if await db.get(Tenant, tenant_id) is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    values = {name: changes[name] for name in LIMITS if name in changes}
    upsert = insert(SocialEntitlement).values(tenant_id=tenant_id, updated_by=updated_by, **values)
    await db.execute(
        upsert.on_conflict_do_update(
            index_elements=[SocialEntitlement.tenant_id],
            set_={**values, "updated_by": updated_by, "updated_at": func.now()},
        )
    )
    entitlement = await db.get(SocialEntitlement, tenant_id, populate_existing=True)
    if entitlement is None:  # the upsert above always leaves a row
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    return entitlement


async def _run(tenant_id: UUID, changes: Mapping[str, int | None], by: str) -> dict[str, object]:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            row = await set_social_limits(db, tenant_id, changes, updated_by=by)
            result: dict[str, object] = {name: getattr(row, name) for name in LIMITS}
            await db.commit()
    finally:
        await engine.dispose()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--by", required=True, help="Who approved the change (kept on the row).")
    for name in LIMITS:
        # SUPPRESS: an option left out is absent, so "none" (clear) differs from "unchanged".
        parser.add_argument(
            f"--{name.replace('_', '-')}",
            type=parse_limit,
            metavar="N|none",
            default=argparse.SUPPRESS,
        )
    args = parser.parse_args()
    changes = {name: getattr(args, name) for name in LIMITS if hasattr(args, name)}
    if not changes:
        parser.error("give at least one limit to change")
    try:
        limits = asyncio.run(_run(args.tenant_id, changes, args.by))
    except UnknownTenantError as err:
        parser.error(str(err))
    print(json.dumps({"tenant_id": str(args.tenant_id), **limits}, indent=2))


if __name__ == "__main__":
    main()
