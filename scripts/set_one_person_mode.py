"""Turn a tenant's one-person mode on or off (NRC-65).

Usage (runs as the database owner, MIGRATION_DATABASE_URL):
    uv run python -m scripts.set_one_person_mode --tenant-id <tenant-uuid> --on --by <operator>
    uv run python -m scripts.set_one_person_mode --tenant-id <tenant-uuid> --off --by <operator>

With the mode on, an active member holding every capability (every role) may approve their own
post, activate or resume their own ads, approve their own budget change and approve and activate
their own rule bundle; each is recorded as done by that one person. Members with fewer roles
still need a second person. The API cannot change the mode: only this script, as the owner.
Prints the members who act alone after the change (none when the mode is off).
"""

import argparse
import asyncio
import json
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.access import capabilities_for, may_act_alone, parse_roles
from app.core.config import OwnerDatabaseSettings
from app.db.session import TenantSession, bind_tenant
from app.models import Membership, Tenant

MAX_OPERATOR: Final = 200


class UnknownTenantError(LookupError):
    pass


@dataclass(frozen=True, slots=True)
class OnePersonModeChange:
    tenant_id: UUID
    one_person_mode: bool
    changed_by: str
    changed_at: datetime
    # Active members who may act alone now, sorted by sub.
    acting_alone: list[str]


def parse_operator(value: str) -> str:
    # NFC for display text (PY-120); collapse runs of whitespace so the name stays on one line.
    name = " ".join(unicodedata.normalize("NFC", value).split())
    if not name or len(name) > MAX_OPERATOR:
        raise argparse.ArgumentTypeError(f"expected 1-{MAX_OPERATOR} characters, got {value!r}")
    return name


async def set_one_person_mode(
    db: AsyncSession, tenant_id: UUID, *, on: bool, changed_by: str
) -> OnePersonModeChange:
    """Set the tenant's mode and record who changed it and when.

    Raises:
        UnknownTenantError: no tenant has this ID.
    """
    changed = (
        await db.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(
                one_person_mode=on,
                one_person_mode_changed_by=changed_by,
                one_person_mode_changed_at=func.now(),
            )
            .returning(Tenant.one_person_mode_changed_at)
        )
    ).scalar_one_or_none()
    if changed is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    members = await db.execute(
        select(Membership.user_sub, Membership.roles)
        .where(Membership.tenant_id == tenant_id, Membership.is_active.is_(True))
        .order_by(Membership.user_sub)
    )
    acting_alone = [
        sub
        for sub, role_names in members
        if may_act_alone(on, capabilities_for(parse_roles(role_names)))
    ]
    return OnePersonModeChange(tenant_id, on, changed_by, changed, acting_alone)


async def _run(tenant_id: UUID, *, on: bool, by: str) -> OnePersonModeChange:
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            change = await set_one_person_mode(db, tenant_id, on=on, changed_by=by)
            await db.commit()
    finally:
        await engine.dispose()
    return change


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--on", dest="on", action="store_true")
    mode.add_argument("--off", dest="on", action="store_false")
    parser.add_argument(
        "--by", type=parse_operator, required=True, help="Who approved the change (kept on it)."
    )
    args = parser.parse_args()
    try:
        change = asyncio.run(_run(args.tenant_id, on=args.on, by=args.by))
    except UnknownTenantError as err:
        parser.error(str(err))
    if change.one_person_mode and not change.acting_alone:
        print(
            "note: no active member holds every role, so nobody acts alone yet",
            file=sys.stderr,
        )
    result = {
        "tenant_id": str(change.tenant_id),
        "one_person_mode": change.one_person_mode,
        "changed_by": change.changed_by,
        "changed_at": change.changed_at.isoformat(),
        "members_acting_alone": change.acting_alone,
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
