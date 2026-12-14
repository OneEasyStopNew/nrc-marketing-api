"""The tenant's people by name: POST /members/lookup and GET /members."""

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.db.session import TenantSession
from tests.conftest import (
    APP_ROLE,
    CREATOR_A_NAME,
    AuthHeaders,
    SeededTenant,
    World,
    as_role,
    seed_tenant,
)

LOOKUP = "/v1/marketing/members/lookup"
MEMBERS = "/v1/marketing/members"


async def test_lookup_names_the_ids_of_the_callers_tenant(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        LOOKUP,
        json={"user_subs": ["creator-a", "reviewer-a", "creator-b", "nobody", "creator-a"]},
        headers=auth("reviewer-a", world.a.tenant_id),
    )

    assert response.status_code == 200
    # One entry per distinct id, in order; reviewer-a has no name set; creator-b belongs to
    # another tenant and nobody to none, so neither is named.
    assert response.json() == {
        "items": [
            {"user_sub": "creator-a", "display_name": CREATOR_A_NAME},
            {"user_sub": "reviewer-a", "display_name": None},
            {"user_sub": "creator-b", "display_name": None},
            {"user_sub": "nobody", "display_name": None},
        ]
    }


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"user_subs": []}, id="empty"),
        pytest.param({"user_subs": [f"u{i}" for i in range(201)]}, id="over-200"),
        pytest.param({"user_subs": ["x" * 129]}, id="id-too-long"),
    ],
)
async def test_lookup_refuses_a_bad_list(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, body: dict[str, object]
) -> None:
    response = await client.post(LOOKUP, json=body, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 422


@pytest.fixture
async def team(connection: AsyncConnection, world: World) -> SeededTenant:
    # After world (which client needs), so the connection is the API's role by now: seed as the
    # owner, then hand it back to the API's role.
    await connection.execute(text("RESET ROLE"))
    async with AsyncSession(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        sync_session_class=TenantSession,
    ) as seed:
        tenant = await seed_tenant(
            seed,
            name="Team",
            members={
                "admin-t": ["admin"],
                "creator-t": ["creator"],
                "reviewer-t": ["reviewer", "publisher"],
            },
            with_policy=False,
            display_names={"admin-t": "Asha Rao", "creator-t": "ben Okafor"},
        )
        await seed_tenant(
            seed,
            name="Other",
            members={"creator-o": ["creator"]},
            with_policy=False,
            display_names={"creator-o": "Asha Other"},
        )
        await seed.commit()
    await as_role(connection, APP_ROLE)
    return tenant


async def test_members_lists_named_people_first_by_name(
    client: httpx.AsyncClient, team: SeededTenant, auth: AuthHeaders
) -> None:
    response = await client.get(MEMBERS, headers=auth("admin-t", team.tenant_id))

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert (body["page"], body["page_size"]) == (1, 20)
    assert [(m["user_sub"], m["display_name"]) for m in body["items"]] == [
        ("admin-t", "Asha Rao"),
        ("creator-t", "ben Okafor"),
        ("reviewer-t", None),
    ]
    assert body["items"][2]["roles"] == ["reviewer", "publisher"]
    assert all(m["is_active"] for m in body["items"])


async def test_members_search_matches_part_of_the_name_or_the_id_and_pages(
    client: httpx.AsyncClient, team: SeededTenant, auth: AuthHeaders
) -> None:
    by_name = await client.get(
        MEMBERS, params={"q": "ASHA"}, headers=auth("admin-t", team.tenant_id)
    )
    by_id = await client.get(
        MEMBERS, params={"q": "reviewer"}, headers=auth("admin-t", team.tenant_id)
    )
    second = await client.get(
        MEMBERS, params={"page": 2, "page_size": 2}, headers=auth("admin-t", team.tenant_id)
    )
    wildcard = await client.get(MEMBERS, params={"q": "%"}, headers=auth("admin-t", team.tenant_id))

    # The other tenant's "Asha Other" is never listed.
    assert [m["user_sub"] for m in by_name.json()["items"]] == ["admin-t"]
    assert [m["user_sub"] for m in by_id.json()["items"]] == ["reviewer-t"]
    assert (second.json()["total"], [m["user_sub"] for m in second.json()["items"]]) == (
        3,
        ["reviewer-t"],
    )
    assert wildcard.json()["total"] == 0


async def test_members_is_for_admins_only(
    client: httpx.AsyncClient, team: SeededTenant, auth: AuthHeaders
) -> None:
    response = await client.get(MEMBERS, headers=auth("creator-t", team.tenant_id))

    assert response.status_code == 403
