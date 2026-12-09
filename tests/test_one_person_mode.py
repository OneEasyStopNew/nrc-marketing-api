"""One-person mode (NRC-65): per tenant, read-only for the API, set by an owner script."""

import argparse
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.tokens import Principal
from app.db.session import bind_tenant
from app.models import Membership, MembershipStudy, Tenant
from app.services.tenancy import load_tenant_context
from scripts.set_one_person_mode import (
    MAX_OPERATOR,
    UnknownTenantError,
    parse_operator,
    set_one_person_mode,
)
from tests.conftest import (
    ALL_ROLES,
    AuthHeaders,
    World,
    app_session,
    owner_session,
)
from tests.conftest import (
    set_one_person_mode as turn_on,
)

API = "/v1/marketing"
SOLO = "solo-both"


async def _member_everywhere(connection: AsyncConnection, world: World) -> None:
    # SOLO holds every role in both tenants.
    for tenant in (world.a, world.b):
        async with owner_session(connection, tenant.tenant_id) as db:
            db.add(Membership(tenant_id=tenant.tenant_id, user_sub=SOLO, roles=ALL_ROLES))
            await db.flush()
            db.add(
                MembershipStudy(tenant_id=tenant.tenant_id, user_sub=SOLO, study_id=tenant.study_id)
            )


async def test_the_mode_is_per_tenant_for_the_same_person(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _member_everywhere(connection, world)
    await turn_on(connection, world.a.tenant_id)

    me = await client.get(f"{API}/me", headers=auth(SOLO))
    context_a = await client.get(f"{API}/context", headers=auth(SOLO, world.a.tenant_id))
    context_b = await client.get(f"{API}/context", headers=auth(SOLO, world.b.tenant_id))
    principal = Principal(sub=SOLO, username=SOLO, scopes=frozenset())
    async with app_session(connection) as db:
        ctx_a = await load_tenant_context(db, principal, world.a.tenant_id)
        ctx_b = await load_tenant_context(db, principal, world.b.tenant_id)

    assert me.status_code == 200, me.text
    flags = {
        m["tenant_id"]: (m["one_person_mode"], m["acts_alone"]) for m in me.json()["memberships"]
    }
    assert flags == {str(world.a.tenant_id): (True, True), str(world.b.tenant_id): (False, False)}
    assert (context_a.json()["one_person_mode"], context_a.json()["acts_alone"]) == (True, True)
    assert (context_b.json()["one_person_mode"], context_b.json()["acts_alone"]) == (False, False)
    # The context every service checks: B still needs a second person.
    assert (ctx_a.acts_alone, ctx_b.acts_alone) == (True, False)


async def test_a_partial_role_member_of_a_one_person_tenant_does_not_act_alone(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await turn_on(connection, world.a.tenant_id)

    response = await client.get(f"{API}/context", headers=auth("reviewer-a", world.a.tenant_id))

    assert response.status_code == 200, response.text
    assert (response.json()["one_person_mode"], response.json()["acts_alone"]) == (True, False)


async def test_the_api_role_cannot_turn_the_mode_on(
    connection: AsyncConnection, world: World
) -> None:
    # world leaves the connection as the API's role.
    with pytest.raises(DBAPIError, match="permission denied"):
        async with connection.begin_nested():
            await connection.execute(
                text("UPDATE tenants SET one_person_mode = true WHERE id = :t"),
                {"t": world.a.tenant_id},
            )

    mode = await connection.scalar(
        select(Tenant.one_person_mode).where(Tenant.id == world.a.tenant_id)
    )
    assert mode is False


async def test_the_script_sets_the_mode_records_who_and_lists_who_acts_alone(
    connection: AsyncConnection, world: World
) -> None:
    await _member_everywhere(connection, world)
    async with owner_session(connection, world.a.tenant_id) as db:
        on = await set_one_person_mode(db, world.a.tenant_id, on=True, changed_by="ops-dinesh")
        off = await set_one_person_mode(db, world.a.tenant_id, on=False, changed_by="ops-2")
        again = await set_one_person_mode(db, world.a.tenant_id, on=True, changed_by="ops-3")
        await bind_tenant(db, world.a.tenant_id)
        tenant = await db.get(Tenant, world.a.tenant_id, populate_existing=True)

        with pytest.raises(UnknownTenantError, match="no tenant"):
            await set_one_person_mode(db, uuid4(), on=True, changed_by="ops")

    assert (on.one_person_mode, on.changed_by, on.acting_alone) == (True, "ops-dinesh", [SOLO])
    assert (off.one_person_mode, off.acting_alone) == (False, [])
    assert again.acting_alone == [SOLO]
    assert tenant is not None
    assert tenant.one_person_mode is True
    assert tenant.one_person_mode_changed_by == "ops-3"
    assert tenant.one_person_mode_changed_at is not None


def test_the_operator_name_is_normalised_and_bounded() -> None:
    assert parse_operator("  Ops\N{NO-BREAK SPACE} Team ") == "Ops Team"
    for bad in ("", "   ", "x" * (MAX_OPERATOR + 1)):
        with pytest.raises(argparse.ArgumentTypeError, match="characters"):
            parse_operator(bad)
