# POST /studies/search: the Studies page's numbered, filtered and sorted list (web app's
# StudySearchQuery, docs/contracts/workspace.md in the web repo).

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.main import create_app
from app.models import MembershipStudy, Study, StudySnapshot
from app.models.enums import Language, RecruitmentStatus
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import AuthHeaders, World, owner_session

STUDIES = "/v1/marketing/studies"
SEARCH = f"{STUDIES}/search"
FIRST_PAGE: dict[str, Any] = {"sort": "title", "direction": "asc", "page": 1, "page_size": 10}
# World A's two studies (conftest): both approved on 1 Nov 2026, titles sort Closed before Open.
WORLD_APPROVED = datetime(2026, 11, 1, tzinfo=UTC)


async def _add_study(
    conn: AsyncConnection,
    tenant_id: UUID,
    title: str,
    *,
    status: RecruitmentStatus | None = RecruitmentStatus.RECRUITING,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    approved_at: datetime = WORLD_APPROVED,
    external_ref: str | None = None,
    member: str = "creator-a",
) -> UUID:
    # A study granted to `member`, with one approved snapshot unless status is None.
    study_id = uuid4()
    async with owner_session(conn, tenant_id) as db:
        db.add(Study(id=study_id, tenant_id=tenant_id, title=title, external_ref=external_ref))
        await db.flush()
        db.add(MembershipStudy(tenant_id=tenant_id, user_sub=member, study_id=study_id))
        if status is not None:
            db.add(
                StudySnapshot(
                    tenant_id=tenant_id,
                    study_id=study_id,
                    version=1,
                    title=title,
                    recruitment_status=status,
                    recruitment_starts_at=starts_at,
                    recruitment_ends_at=ends_at,
                    language=Language.EN,
                    facts=SYNTHETIC_FACTS,
                    source_ref="synthetic:test-fixture",
                    approved_by="synthetic-fixture",
                    approved_at=approved_at,
                    is_synthetic=True,
                )
            )
    return study_id


async def _search(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    *,
    sub: str = "creator-a",
    **body: Any,
) -> dict[str, Any]:
    response = await client.post(SEARCH, headers=auth(sub, tenant_id), json=FIRST_PAGE | body)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


def _ids(page: dict[str, Any]) -> list[str]:
    return [item["study_id"] for item in page["items"]]


async def test_search_lists_studies_by_title_as_get_studies_gives_them(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    page = await _search(client, auth, world.a.tenant_id)
    listed = await client.get(STUDIES, headers=auth("creator-a", world.a.tenant_id))

    assert page["total"] == 2
    assert page["page"] == 1
    assert page["page_size"] == 10
    assert page["items"] == listed.json()["items"]
    assert set(page) == {"items", "total", "page", "page_size"}


@pytest.mark.parametrize(
    "availability",
    ["recruiting", "not_yet_recruiting", "recruitment_ended", "closed", "no_approved_snapshot"],
)
async def test_availability_filter_matches_what_each_study_reports(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    availability: str,
) -> None:
    now = datetime.now(UTC)
    tenant = world.a.tenant_id
    expected = {
        "recruiting": {str(world.a.study_id)},
        "closed": {str(world.a.closed_study_id)},
        "not_yet_recruiting": {
            str(
                await _add_study(
                    connection, tenant, "Starts later", starts_at=now + timedelta(days=30)
                )
            )
        },
        "recruitment_ended": {
            str(await _add_study(connection, tenant, "Ended", ends_at=now - timedelta(days=1)))
        },
        "no_approved_snapshot": {
            str(await _add_study(connection, tenant, "Awaiting facts", status=None))
        },
    }
    # Closed wins over dates that are still open, as recruitment_phase reads it.
    expected["closed"].add(
        str(
            await _add_study(
                connection,
                tenant,
                "Closed early",
                status=RecruitmentStatus.CLOSED,
                ends_at=now + timedelta(days=30),
            )
        )
    )

    page = await _search(client, auth, tenant, availability=[availability])

    assert set(_ids(page)) == expected[availability]
    assert page["total"] == len(expected[availability])
    assert {item["availability"] for item in page["items"]} == {availability}


async def test_several_availabilities_mean_any_of_them(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    waiting = await _add_study(connection, world.a.tenant_id, "Awaiting facts", status=None)

    page = await _search(
        client, auth, world.a.tenant_id, availability=["recruiting", "no_approved_snapshot"]
    )

    assert set(_ids(page)) == {str(world.a.study_id), str(waiting)}


async def test_words_match_the_title_or_external_ref_in_any_case(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tenant = world.a.tenant_id
    by_ref = await _add_study(connection, tenant, "Heart health", external_ref="NCT-0042")
    percent = await _add_study(connection, tenant, "100% remote visits")

    title = await _search(client, auth, tenant, q="  OPEN study ")
    ref = await _search(client, auth, tenant, q="nct-0042")
    literal = await _search(client, auth, tenant, q="%")
    nothing = await _search(client, auth, tenant, q="no such words")
    blank = await _search(client, auth, tenant, q="   ")

    assert _ids(title) == [str(world.a.study_id)]
    assert _ids(ref) == [str(by_ref)]
    assert _ids(literal) == [str(percent)]
    assert nothing["items"] == []
    assert nothing["total"] == 0
    assert blank["total"] == 4


async def test_approved_days_are_whole_utc_days_both_ends_included(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tenant = world.a.tenant_id
    first_moment = await _add_study(
        connection, tenant, "Approved at midnight", approved_at=datetime(2026, 12, 3, tzinfo=UTC)
    )
    last_moment = await _add_study(
        connection,
        tenant,
        "Approved just before midnight",
        approved_at=datetime(2026, 12, 4, 23, 59, 59, tzinfo=UTC),
    )
    await _add_study(
        connection, tenant, "Approved the next day", approved_at=datetime(2026, 12, 5, tzinfo=UTC)
    )
    await _add_study(connection, tenant, "Awaiting facts", status=None)

    window = await _search(
        client, auth, tenant, approved_from="2026-12-03", approved_to="2026-12-04"
    )
    from_only = await _search(client, auth, tenant, approved_from="2026-12-05")
    to_only = await _search(client, auth, tenant, approved_to="2026-11-01")

    assert set(_ids(window)) == {str(first_moment), str(last_moment)}
    assert from_only["total"] == 1
    assert set(_ids(to_only)) == {str(world.a.study_id), str(world.a.closed_study_id)}


@pytest.mark.parametrize("direction", ["asc", "desc"])
async def test_approved_sort_puts_studies_without_facts_last_either_way(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    direction: str,
) -> None:
    tenant = world.a.tenant_id
    newer = await _add_study(
        connection, tenant, "Newer", approved_at=datetime(2026, 12, 1, tzinfo=UTC)
    )
    waiting = await _add_study(connection, tenant, "Awaiting facts", status=None)
    # World A's two studies share an approval time, so they tie and sort by study_id.
    tied = sorted([str(world.a.study_id), str(world.a.closed_study_id)])

    page = await _search(client, auth, tenant, sort="approved_at", direction=direction)

    dated = [str(newer), *tied] if direction == "desc" else [*tied, str(newer)]
    assert _ids(page) == [*dated, str(waiting)]


async def test_title_sort_runs_both_ways(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    ascending = await _search(client, auth, world.a.tenant_id)
    descending = await _search(client, auth, world.a.tenant_id, direction="desc")

    assert _ids(ascending) == [str(world.a.closed_study_id), str(world.a.study_id)]
    assert _ids(descending) == list(reversed(_ids(ascending)))


async def test_pages_are_numbered_and_a_page_past_the_end_gives_the_last(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tenant = world.a.tenant_id
    for number in range(11):
        await _add_study(connection, tenant, f"Study {number:02d}")

    first = await _search(client, auth, tenant)
    second = await _search(client, auth, tenant, page=2)
    past_end = await _search(client, auth, tenant, page=9)

    assert first["total"] == second["total"] == 13
    assert len(first["items"]) == 10
    assert len(second["items"]) == 3
    assert not set(_ids(first)) & set(_ids(second))
    assert past_end["page"] == 2
    assert past_end["items"] == second["items"]


async def test_only_granted_studies_of_the_tenant_are_searched(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    reviewer_only = await _add_study(
        connection, world.a.tenant_id, "Reviewer only", member="reviewer-a"
    )

    creator = await _search(client, auth, world.a.tenant_id)
    reviewer = await _search(client, auth, world.a.tenant_id, sub="reviewer-a")
    other_tenant = await _search(client, auth, world.b.tenant_id, sub="creator-b")
    not_a_member = await client.post(
        SEARCH, headers=auth("creator-b", world.a.tenant_id), json=FIRST_PAGE
    )

    assert str(reviewer_only) not in _ids(creator)
    assert str(reviewer_only) in _ids(reviewer)
    assert set(_ids(other_tenant)) == {str(world.b.study_id), str(world.b.closed_study_id)}
    assert not_a_member.status_code == 403


async def test_search_needs_a_token_and_no_idempotency_key(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    anonymous = await client.post(
        SEARCH, headers={"X-Tenant-Id": str(world.a.tenant_id)}, json=FIRST_PAGE
    )
    operation = create_app().openapi()["paths"][SEARCH]["post"]

    assert anonymous.status_code == 401
    assert "Idempotency-Key" not in {p["name"] for p in operation.get("parameters", [])}
    assert operation["operationId"] == "search_studies"


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"page_size": 25}, "page_size"),
        ({"page": 0}, "page"),
        ({"sort": "external_ref"}, "sort"),
        ({"direction": "up"}, "direction"),
        ({"availability": ["open"]}, "availability"),
        ({"q": "x" * 201}, "q"),
        ({"approved_from": "2026-12-01T00:00:00Z"}, "approved_from"),
        ({"approved_to": "2026-02-30"}, "approved_to"),
        ({"cursor": "abc"}, "cursor"),
    ],
)
async def test_bad_searches_are_refused_with_the_field(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, change: dict[str, Any], field: str
) -> None:
    response = await client.post(
        SEARCH, headers=auth("creator-a", world.a.tenant_id), json=FIRST_PAGE | change
    )

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert field in {str(part) for error in body["details"]["fields"] for part in error["loc"]}


async def test_an_approved_range_that_ends_before_it_starts_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        SEARCH,
        headers=auth("creator-a", world.a.tenant_id),
        json=FIRST_PAGE | {"approved_from": "2026-12-05", "approved_to": "2026-12-04"},
    )

    assert response.status_code == 422
    assert (
        "approved_from must not be after approved_to"
        in response.json()["details"]["fields"][0]["msg"]
    )


async def test_missing_sort_or_page_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        SEARCH, headers=auth("creator-a", world.a.tenant_id), json={"page": 1, "page_size": 10}
    )

    assert response.status_code == 422
    missing = {error["loc"][-1] for error in response.json()["details"]["fields"]}
    assert missing == {"sort", "direction"}
