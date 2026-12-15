"""What changed in the tenant (POST /activity/search), for Home's recent activity."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import CREATOR_A_NAME, AuthHeaders, World, owner_sql

SEARCH = "/v1/marketing/activity/search"


async def _draft(client: httpx.AsyncClient, auth: AuthHeaders, world: World, prompt: str) -> str:
    response = await client.post(
        "/v1/marketing/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": prompt,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    creative_id: str = response.json()["id"]
    return creative_id


async def _stamp(
    connection: AsyncConnection, world: World, creative_id: str, created_at: datetime
) -> None:
    # now() is one value per test transaction, so drafts made in a test tie unless told apart.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE creatives SET created_at = :at WHERE id = :id",
        {"at": created_at, "id": creative_id},
    )


async def test_lists_drafts_started_with_who_by_name_newest_first(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    first = await _draft(client, auth, world, "Adults with asthma may join a research study.")
    second = await _draft(client, auth, world, "A second post about the same study.")
    now = datetime.now(UTC)
    await _stamp(connection, world, first, now - timedelta(minutes=5))
    await _stamp(connection, world, second, now)

    response = await client.post(SEARCH, json={}, headers=auth("reviewer-a", world.a.tenant_id))

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["total"], body["page"], body["page_size"]) == (2, 1, 10)
    # Newest first. Two drafts made in the same instant tie on "at", and the tie breaks on the
    # random id, so the order is checked on "at" and the drafts are found by id (CI saw the tie).
    assert {item["href"] for item in body["items"]} == {
        f"/marketing/create/{second}",
        f"/marketing/create/{first}",
    }
    ats = [item["at"] for item in body["items"]]
    assert ats == sorted(ats, reverse=True)
    item = next(item for item in body["items"] if item["id"] == f"draft:{first}")
    assert (item["actor"], item["action"]) == (CREATOR_A_NAME, "started a draft for")
    assert item["target"].endswith(": Adults with asthma may join a research study.")


async def test_entries_with_the_same_time_come_in_a_fixed_order_in_both_directions(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    drafts = [await _draft(client, auth, world, f"Post number {n}.") for n in range(3)]
    tied = datetime.now(UTC)
    for draft in drafts:
        await _stamp(connection, world, draft, tied)
    headers = auth("reviewer-a", world.a.tenant_id)

    newest = await client.post(SEARCH, json={}, headers=headers)
    oldest = await client.post(SEARCH, json={"direction": "asc"}, headers=headers)

    # The tie is broken by the entry id, ascending, whichever way the times are sorted.
    expected = [f"/marketing/create/{draft}" for draft in sorted(drafts)]
    assert [item["href"] for item in newest.json()["items"]] == expected
    assert [item["href"] for item in oldest.json()["items"]] == expected


async def test_searches_the_person_the_action_and_the_post_and_filters_days(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    await _draft(client, auth, world, "Adults with asthma may join a research study.")
    headers = auth("creator-a", world.a.tenant_id)

    by_person = await client.post(SEARCH, json={"q": "priya"}, headers=headers)
    by_post = await client.post(SEARCH, json={"q": "ASTHMA"}, headers=headers)
    nothing = await client.post(SEARCH, json={"q": "100%"}, headers=headers)
    future = await client.post(SEARCH, json={"from": "2999-01-01"}, headers=headers)
    oldest = await client.post(SEARCH, json={"direction": "asc"}, headers=headers)

    assert by_person.json()["total"] == by_post.json()["total"] == 1
    assert nothing.json()["total"] == 0
    assert future.json()["total"] == 0
    assert oldest.json()["total"] == 1


async def test_other_tenants_see_nothing_and_bad_queries_are_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    await _draft(client, auth, world, "Adults with asthma may join a research study.")

    other = await client.post(SEARCH, json={}, headers=auth("creator-b", world.b.tenant_id))
    bad_size = await client.post(
        SEARCH, json={"page_size": 15}, headers=auth("creator-a", world.a.tenant_id)
    )
    unknown = await client.post(
        SEARCH, json={"sort": "at", "extra": 1}, headers=auth("creator-a", world.a.tenant_id)
    )

    assert other.json()["total"] == 0
    assert bad_size.status_code == 422
    assert unknown.status_code == 422
