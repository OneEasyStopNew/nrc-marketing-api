"""Setting the names members are shown by (scripts.set_display_names,)."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.db.session import TenantSession
from app.models import Membership
from scripts.grant_access import UnknownTenantError
from scripts.set_display_names import set_display_names
from tests.conftest import seed_tenant


def _owner_session(conn: AsyncConnection) -> AsyncSession:
    return AsyncSession(
        bind=conn,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        sync_session_class=TenantSession,
    )


async def test_sets_names_of_members_only_and_keeps_their_roles(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await seed_tenant(
            db,
            name="Demo",
            members={"sub-a": ["admin"], "sub-b": ["creator", "reviewer"]},
            with_policy=False,
        )

        updated, missing = await set_display_names(
            db, tenant.tenant_id, {"sub-a": "Asha Rao", "sub-b": "Ben Okafor", "sub-x": "Nobody"}
        )

        rows = (
            await db.execute(
                select(Membership.user_sub, Membership.display_name, Membership.roles)
                .where(Membership.tenant_id == tenant.tenant_id)
                .order_by(Membership.user_sub)
            )
        ).all()
    assert (updated, missing) == (["sub-a", "sub-b"], ["sub-x"])
    assert [tuple(row) for row in rows] == [
        ("sub-a", "Asha Rao", ["admin"]),
        ("sub-b", "Ben Okafor", ["creator", "reviewer"]),
    ]


async def test_unknown_tenant_is_rejected(connection: AsyncConnection) -> None:
    async with _owner_session(connection) as db:
        with pytest.raises(UnknownTenantError):
            await set_display_names(db, uuid4(), {"sub-a": "Asha"})
