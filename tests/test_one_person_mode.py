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
from app.models import Membership, MembershipStudy, OnePersonModeEvent, Tenant
from app.services.tenancy import load_tenant_context
from scripts.set_one_person_mode import (
    MAX_OPERATOR,
    MAX_REFERENCE,
    UnknownTenantError,
    parse_operator,
    parse_reference,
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

SIGN_OFF = "Edwin (NRC) 7 Dec: one-person mode for the NRC tenant only"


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
        on = await set_one_person_mode(
            db, world.a.tenant_id, on=True, changed_by="ops-dinesh", reference=SIGN_OFF
        )
        off = await set_one_person_mode(
            db, world.a.tenant_id, on=False, changed_by="ops-2", reference="Pause for audit"
        )
        again = await set_one_person_mode(
            db, world.a.tenant_id, on=True, changed_by="ops-3", reference=SIGN_OFF
        )
        await bind_tenant(db, world.a.tenant_id)
        tenant = await db.get(Tenant, world.a.tenant_id, populate_existing=True)
        events = (
            await db.scalars(
                select(OnePersonModeEvent)
                .where(OnePersonModeEvent.tenant_id == world.a.tenant_id)
                .order_by(OnePersonModeEvent.created_at, OnePersonModeEvent.id)
            )
        ).all()

        with pytest.raises(UnknownTenantError, match="no tenant"):
            await set_one_person_mode(db, uuid4(), on=True, changed_by="ops", reference=SIGN_OFF)

    assert (on.one_person_mode, on.changed_by, on.acting_alone) == (True, "ops-dinesh", [SOLO])
    assert (off.one_person_mode, off.acting_alone) == (False, [])
    assert again.acting_alone == [SOLO]
    assert tenant is not None
    assert tenant.one_person_mode is True
    assert tenant.one_person_mode_changed_by == "ops-3"
    assert tenant.one_person_mode_changed_at is not None
    # The tenant row keeps the latest change; every turn on and off stays on record.
    assert {(e.from_mode, e.to_mode, e.changed_by, e.reference) for e in events} == {
        (False, True, "ops-dinesh", SIGN_OFF),
        (True, False, "ops-2", "Pause for audit"),
        (False, True, "ops-3", SIGN_OFF),
    }
    assert (on.previous_mode, off.previous_mode, again.previous_mode) == (False, True, False)


async def test_the_api_and_worker_cannot_read_or_write_the_mode_history(
    connection: AsyncConnection,
) -> None:
    rows = await connection.execute(
        text(
            "SELECT r.role, has_table_privilege(r.role, 'one_person_mode_events', p.priv) AS held"
            " FROM (VALUES ('marketing_app'), ('marketing_worker')) AS r(role),"
            " (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE')) AS p(priv)"
        )
    )

    assert not any(row.held for row in rows)


def test_the_sign_off_reference_is_one_bounded_line() -> None:
    assert parse_reference(" Edwin,\t7 Dec:  NRC tenant only ") == "Edwin, 7 Dec: NRC tenant only"
    for bad in ("", "  ", "x" * (MAX_REFERENCE + 1)):
        with pytest.raises(argparse.ArgumentTypeError, match="characters"):
            parse_reference(bad)


def test_the_operator_name_is_normalised_and_bounded() -> None:
    assert parse_operator("  Ops\N{NO-BREAK SPACE} Team ") == "Ops Team"
    for bad in ("", "   ", "x" * (MAX_OPERATOR + 1)):
        with pytest.raises(argparse.ArgumentTypeError, match="characters"):
            parse_operator(bad)
