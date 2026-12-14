"""Set the names members are shown by, without touching their roles.

Usage (runs as the database owner, MIGRATION_DATABASE_URL; on staging through deploy/ops-job.sh):
    uv run python -m scripts.set_display_names --tenant-id <tenant-uuid> \
        --name <cognito-sub>="Prabhu Charan" --name <cognito-sub>="Praneeth Velaga"

Only existing memberships change: an id that is no member of the tenant is reported and left
out, and nothing is created. Safe to re-run. Names are normalised like scripts.grant_access's
(NFC, one line, at most 200 characters).
"""

import argparse
import asyncio
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import Membership, Tenant
from scripts.grant_access import UnknownTenantError, parse_display_name


async def set_display_names(
    db: AsyncSession, tenant_id: UUID, names: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    """Set each member's display name; returns (updated subs, subs that are no member)."""
    if await db.get(Tenant, tenant_id) is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    members = set(
        await db.scalars(
            select(Membership.user_sub).where(
                Membership.tenant_id == tenant_id, Membership.user_sub.in_(set(names))
            )
        )
    )
    updated = []
    for sub, name in names.items():
        if sub not in members:
            continue
        await db.execute(
            update(Membership)
            .where(Membership.tenant_id == tenant_id, Membership.user_sub == sub)
            .values(display_name=name)
        )
        updated.append(sub)
    return updated, sorted(set(names) - members)


async def _run(tenant_id: UUID, names: Mapping[str, str]) -> None:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            updated, missing = await set_display_names(db, tenant_id, names)
            await db.commit()
    finally:
        await engine.dispose()
    print(f"Names set for {len(updated)} member(s).")
    for sub in missing:
        print(f"Not a member of the tenant, left out: {sub}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument(
        "--name",
        dest="names",
        action="append",
        type=parse_display_name,
        required=True,
        metavar='SUB="Display name"',
    )
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.tenant_id, dict(args.names)))
    except UnknownTenantError as err:
        parser.error(str(err))


if __name__ == "__main__":
    main()
