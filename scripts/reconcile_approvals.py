"""Record invalidations for approvals that went stale without an edit (NRC-12 reconcile).

A policy activation or retraction, a new study snapshot, a new image or validation run, an
expired media authorization or the approval's own expiry make an approval stale. Reads always
compute this live; this run records the evidence (approval_invalidations, source reconcile) so
the history shows when and why. Idempotent: run it on a schedule, as often as wanted.

Usage (runs as the database owner, MIGRATION_DATABASE_URL), every tenant or one:
    uv run python -m scripts.reconcile_approvals [--tenant-id <tenant-uuid>]

Prints `tenant=<id> invalidations=<new rows>` per tenant: ids and counts only.
"""

import argparse
import asyncio
import sys
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import Tenant
from app.services.approvals import reconcile_approvals


async def reconcile(engine: AsyncEngine, tenant_ids: list[UUID] | None = None) -> list[str]:
    """Reconcile each tenant in its own transaction, bound to that tenant (RLS)."""
    async with AsyncSession(engine, sync_session_class=TenantSession) as db:
        if tenant_ids is None:
            tenant_ids = list(await db.scalars(select(Tenant.id).order_by(Tenant.id)))
    lines = []
    for tenant_id in tenant_ids:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            await bind_tenant(db, tenant_id)
            recorded = await reconcile_approvals(db, tenant_id)
            await db.commit()
        lines.append(f"tenant={tenant_id} invalidations={recorded}")
    return lines


async def _run(tenant_ids: list[UUID] | None) -> list[str]:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        return await reconcile(engine, tenant_ids)
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, action="append", dest="tenant_ids")
    args = parser.parse_args()
    for line in asyncio.run(_run(args.tenant_ids)):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
