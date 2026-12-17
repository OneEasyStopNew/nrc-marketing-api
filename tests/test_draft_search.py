# POST /creatives/search: the drafts list the web app pages through (web PR #17).

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncConnection

from app.main import create_app
from app.models import MembershipStudy
from app.models.enums import (
    ApprovalDecision,
    BundleLifecycleState,
    Outcome,
    PostFormat,
    ValidationInputKind,
)
from tests.conftest import CREATOR_A_NAME, AuthHeaders, World, add_policy_bundle, owner_session
from tests.web_zod import DRAFT_SUMMARY, DRAFT_VALIDATION, check_page
from tests.workspace_world import (
    API,
    BASE_TIME,
    add_decision,
    add_draft,
    add_image,
    add_open_job,
    add_run,
)

SEARCH = f"{API}/creatives/search"
FIRST_PAGE: dict[str, Any] = {
    "sort": "updated_at",
    "direction": "desc",
    "page": 1,
    "page_size": 20,
}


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
    assert check_page(page, DRAFT_SUMMARY, DRAFT_VALIDATION) == []
    return page


def _by_id(page: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in page["items"]}


async def test_each_draft_shows_its_check_and_review_state(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        retired = await add_policy_bundle(
            await db.connection(), a.tenant_id, 2, BundleLifecycleState.RETIRED
        )
        not_run = await add_draft(db, a)
        passed = await add_draft(db, a)
        await add_run(db, a, passed)
        await add_run(db, a, passed, kind=ValidationInputKind.IMAGE)
        failed = await add_draft(db, a)
        await add_run(db, a, failed, outcome=Outcome.FAIL)
        await add_run(db, a, failed, kind=ValidationInputKind.TEXT)
        needs_review = await add_draft(db, a, caption="Taking part is voluntary.")
        await add_run(db, a, needs_review, outcome=Outcome.NEEDS_REVIEW, findings=2)
        await add_run(db, a, needs_review, kind=ValidationInputKind.TEXT)
        await add_run(db, a, needs_review, kind=ValidationInputKind.IMAGE)
        caption_unchecked = await add_draft(db, a, caption="Taking part is voluntary.")
        await add_run(db, a, caption_unchecked)
        running = await add_draft(db, a)
        await add_run(db, a, running)
        await add_open_job(db, a, running, kind=ValidationInputKind.TEXT)
        edited = await add_draft(db, a, versions=2)
        await add_run(db, a, edited, version=1)
        old_policy = await add_draft(db, a)
        await add_run(db, a, old_policy, policy_bundle_id=retired, policy_version=2)
        image_post = await add_draft(db, a, post_format=PostFormat.FEED_IMAGE)
        await add_run(db, a, image_post)
        await add_image(db, a, image_post)
        approved = await add_draft(db, a)
        await add_run(db, a, approved)
        await add_decision(db, a, approved)
        sent_back = await add_draft(db, a, versions=2)
        await add_run(db, a, sent_back, version=1)
        await add_decision(
            db, a, sent_back, decision=ApprovalDecision.REQUEST_CHANGES, reason="Shorten it."
        )
        rejected = await add_draft(db, a)
        await add_run(db, a, rejected)
        await add_decision(db, a, rejected, decision=ApprovalDecision.REJECT, reason="Off brief.")
        approved_then_edited = await add_draft(db, a, versions=2)
        await add_run(db, a, approved_then_edited, version=1)
        await add_decision(db, a, approved_then_edited, version=1)
        await add_run(db, a, approved_then_edited, version=2)
        await add_run(db, a, approved_then_edited, version=2, kind=ValidationInputKind.IMAGE)

    page = await _search(client, auth, a.tenant_id)

    rows = _by_id(page)
    expected = {
        not_run: ("NOT_RUN", "NOT_SUBMITTED"),
        passed: ("PASS", "PENDING"),
        failed: ("FAIL", "NOT_SUBMITTED"),
        needs_review: ("NEEDS_REVIEW", "PENDING"),
        caption_unchecked: ("PASS", "NOT_SUBMITTED"),
        running: ("RUNNING", "NOT_SUBMITTED"),
        edited: ("STALE", "NOT_SUBMITTED"),
        old_policy: ("STALE", "NOT_SUBMITTED"),
        image_post: ("PASS", "NOT_SUBMITTED"),
        approved: ("PASS", "APPROVED"),
        sent_back: ("STALE", "CHANGES_REQUESTED"),
        rejected: ("PASS", "REJECTED"),
        approved_then_edited: ("PASS", "PENDING"),
    }
    assert {UUID(key): (row["validation"], row["review"]) for key, row in rows.items()} == expected
    assert rows[str(image_post)]["has_image"] is True
    assert rows[str(passed)]["has_image"] is False
    assert page["counts"] == {
        "NOT_RUN": 1,
        "PASS": 6,
        "FAIL": 1,
        "NEEDS_REVIEW": 1,
        "RUNNING": 1,
        "STALE": 3,
    }
    assert page["total"] == len(expected)
    item = rows[str(edited)]
    assert item["version"] == 2
    assert item["study_id"] == str(a.study_id)
    assert item["study_title"] == "[SYNTHETIC] Open study"
    assert item["created_by"] == "creator-a"
    assert item["prompt_preview"].endswith("(edit 2)")
    assert item["created_at"] == BASE_TIME.isoformat().replace("+00:00", "Z")


async def test_an_approval_goes_stale_on_expiry_invalidation_new_run_or_policy_change(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    now = datetime.now(UTC)
    async with owner_session(connection, a.tenant_id) as db:
        expired = await add_draft(db, a)
        await add_run(db, a, expired)
        await add_decision(
            db, a, expired, created_at=now - timedelta(days=31), expires_at=now - timedelta(days=1)
        )
        rerun = await add_draft(db, a)
        await add_run(db, a, rerun)
        await add_decision(db, a, rerun, created_at=now - timedelta(hours=2))
        await add_run(db, a, rerun, created_at=now - timedelta(hours=1))
        other_policy = await add_draft(db, a)
        await add_run(db, a, other_policy)
        await add_decision(db, a, other_policy, policy_version=7)
        superseded = await add_draft(db, a)
        await add_run(db, a, superseded)
        await add_decision(db, a, superseded, sequence=1, created_at=now - timedelta(hours=3))
        await add_decision(
            db,
            a,
            superseded,
            sequence=2,
            decision=ApprovalDecision.REJECT,
            reason="Wrong site.",
            created_at=now - timedelta(hours=2),
        )

    rows = _by_id(await _search(client, auth, a.tenant_id))

    assert rows[str(expired)]["review"] == "STALE"
    assert rows[str(rerun)]["review"] == "STALE"
    assert rows[str(other_policy)]["review"] == "STALE"
    assert rows[str(superseded)]["review"] == "REJECTED"


async def test_filters_narrow_the_rows_but_counts_ignore_the_validation_filter(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        early = await add_draft(db, a, created_at=BASE_TIME - timedelta(days=3))
        await add_run(db, a, early)
        await add_run(db, a, early, kind=ValidationInputKind.IMAGE)
        late = await add_draft(db, a, created_at=BASE_TIME + timedelta(days=2))
        await add_run(db, a, late, outcome=Outcome.FAIL)
        other_author = await add_draft(db, a, created_by="reviewer-a")
        closed = await add_draft(db, a, study_id=a.closed_study_id)

    failing = await _search(client, auth, a.tenant_id, validation=["FAIL"])
    pending = await _search(client, auth, a.tenant_id, review=["PENDING"])
    by_study = await _search(client, auth, a.tenant_id, study_id=str(a.closed_study_id))
    by_author = await _search(client, auth, a.tenant_id, created_by="reviewer-a")
    created = await _search(
        client, auth, a.tenant_id, created_from="2026-11-28", created_to="2026-11-28"
    )
    updated = await _search(client, auth, a.tenant_id, updated_from="2026-12-03")
    none_left = await _search(client, auth, a.tenant_id, validation=[], review=["APPROVED"])

    assert [row["id"] for row in failing["items"]] == [str(late)]
    assert failing["total"] == 1
    assert failing["counts"] == {"PASS": 1, "FAIL": 1, "NOT_RUN": 2}
    assert [row["id"] for row in pending["items"]] == [str(early)]
    assert [row["id"] for row in by_study["items"]] == [str(closed)]
    assert [row["id"] for row in by_author["items"]] == [str(other_author)]
    assert [row["id"] for row in created["items"]] == [str(early)]
    assert [row["id"] for row in updated["items"]] == [str(late)]
    assert (none_left["items"], none_left["total"], none_left["counts"]) == ([], 0, {})


async def test_search_words_match_the_brief_study_and_creator_literally(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        percent = await add_draft(db, a, prompt="Get 100% of the facts about the BP_Study visit.")
        plain = await add_draft(db, a, prompt="Learn about a study near you.")
        by_reviewer = await add_draft(db, a, prompt="Volunteers wanted.", created_by="reviewer-a")

    async def ids(q: str) -> set[str]:
        return {row["id"] for row in (await _search(client, auth, a.tenant_id, q=q))["items"]}

    assert await ids("100%") == {str(percent)}
    assert await ids("bp_study") == {str(percent)}
    # A wildcard is a character, not "anything".
    assert await ids("%") == {str(percent)}
    assert await ids("_") == {str(percent)}
    assert await ids("NEAR YOU") == {str(plain)}
    assert await ids("synthetic] open") == {str(percent), str(plain), str(by_reviewer)}
    assert await ids(CREATOR_A_NAME.split()[0].lower()) == {str(percent), str(plain)}
    assert await ids("reviewer-a") == {str(by_reviewer)}
    assert await ids("   ") == {str(percent), str(plain), str(by_reviewer)}
    assert await ids("'; DROP TABLE creatives; --") == set()


async def test_each_row_carries_a_short_caption_and_search_looks_inside_it(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    long_caption = "Taking part is voluntary. " * 6 + "Ask the study team about 50%_extras."
    async with owner_session(connection, a.tenant_id) as db:
        short = await add_draft(db, a, prompt="Brief one.", caption="Taking part is voluntary.")
        long = await add_draft(db, a, prompt="Brief two.", caption=long_caption)
        bare = await add_draft(db, a, prompt="Brief three.")

    rows = _by_id(await _search(client, auth, a.tenant_id))
    assert rows[str(short)]["caption_preview"] == "Taking part is voluntary."
    assert rows[str(long)]["caption_preview"] == long_caption[:80]
    assert len(rows[str(long)]["caption_preview"]) == 80
    assert rows[str(bare)]["caption_preview"] is None

    async def ids(q: str) -> set[str]:
        return {row["id"] for row in (await _search(client, auth, a.tenant_id, q=q))["items"]}

    # A caption word the brief does not have, past the 80-character preview, matched literally.
    assert await ids("voluntary") == {str(short), str(long)}
    assert await ids("50%_extras") == {str(long)}
    assert await ids("50%x") == set()


async def test_sorts_with_id_tiebreak_and_pages_with_a_total(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        made = [
            await add_draft(
                db,
                a,
                prompt=f"Study visit {index:02d}",
                created_at=BASE_TIME + timedelta(minutes=index),
                # Two drafts share every timestamp, so the id decides between them.
                updated_at=BASE_TIME + timedelta(minutes=index // 2),
            )
            for index in range(12)
        ]

    newest = await _search(client, auth, a.tenant_id, sort="created_at", page_size=10)
    second = await _search(client, auth, a.tenant_id, sort="created_at", page_size=10, page=2)
    past_end = await _search(client, auth, a.tenant_id, sort="created_at", page_size=10, page=9)
    by_prompt = await _search(
        client, auth, a.tenant_id, sort="prompt_preview", direction="asc", page_size=10
    )
    by_update = await _search(client, auth, a.tenant_id, direction="asc", page_size=50)

    by_creation = [str(c) for c in reversed(made)]
    assert [row["id"] for row in newest["items"]] == by_creation[:10]
    assert (newest["total"], newest["page"], newest["page_size"]) == (12, 1, 10)
    assert [row["id"] for row in second["items"]] == by_creation[10:]
    assert (past_end["page"], [row["id"] for row in past_end["items"]]) == (2, by_creation[10:])
    assert [row["prompt_preview"] for row in by_prompt["items"]] == [
        f"Study visit {index:02d}" for index in range(10)
    ]
    expected_update = [
        str(c) for pair in range(6) for c in sorted(made[2 * pair : 2 * pair + 2], key=str)
    ]
    assert [row["id"] for row in by_update["items"]] == expected_update


async def test_only_drafts_of_the_callers_tenant_and_studies_are_listed(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        open_study = await add_draft(db, world.a)
        await add_draft(db, world.a, study_id=world.a.closed_study_id)
        # reviewer-a keeps tenant A but loses the closed study.
        await db.execute(
            delete(MembershipStudy).where(
                MembershipStudy.user_sub == "reviewer-a",
                MembershipStudy.study_id == world.a.closed_study_id,
            )
        )
    async with owner_session(connection, world.b.tenant_id) as db:
        tenant_b = await add_draft(db, world.b, created_by="creator-b")

    reviewer = await _search(client, auth, world.a.tenant_id, sub="reviewer-a")
    in_b = await _search(client, auth, world.b.tenant_id, sub="creator-b")
    unknown_study = await _search(
        client, auth, world.a.tenant_id, sub="reviewer-a", study_id=str(world.a.closed_study_id)
    )
    foreign = await client.post(
        SEARCH, headers=auth("creator-b", world.a.tenant_id), json=FIRST_PAGE
    )

    assert [row["id"] for row in reviewer["items"]] == [str(open_study)]
    assert reviewer["counts"] == {"NOT_RUN": 1}
    assert [row["id"] for row in in_b["items"]] == [str(tenant_b)]
    assert unknown_study["total"] == 0
    assert foreign.status_code == 403


async def test_search_needs_a_token_and_no_idempotency_key(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    anonymous = await client.post(
        SEARCH, headers={"X-Tenant-Id": str(world.a.tenant_id)}, json=FIRST_PAGE
    )
    plain = await client.post(SEARCH, headers=auth("creator-a", world.a.tenant_id), json=FIRST_PAGE)
    operation = create_app().openapi()["paths"][SEARCH]["post"]

    assert anonymous.status_code == 401
    assert plain.status_code == 200
    assert "Idempotency-Key" not in {p["name"] for p in operation.get("parameters", [])}
    assert operation["operationId"] == "search_creatives"


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"page_size": 25}, "page_size"),
        ({"page": 0}, "page"),
        ({"sort": "study_title"}, "sort"),
        ({"direction": "up"}, "direction"),
        ({"validation": ["DONE"]}, "validation"),
        ({"review": ["PENDING", "LATER"]}, "review"),
        ({"q": "x" * 201}, "q"),
        ({"updated_from": "2026-12-01T00:00:00Z"}, "updated_from"),
        ({"created_to": "2026-02-30"}, "created_to"),
        ({"study_id": "not-a-uuid"}, "study_id"),
        ({"limit": 10}, "limit"),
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


async def test_a_range_that_ends_before_it_starts_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        SEARCH,
        headers=auth("creator-a", world.a.tenant_id),
        json=FIRST_PAGE | {"updated_from": "2026-12-05", "updated_to": "2026-12-04"},
    )

    assert response.status_code == 422
    assert (
        "updated_from must not be after updated_to"
        in response.json()["details"]["fields"][0]["msg"]
    )


async def test_missing_sort_or_page_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        SEARCH, headers=auth("creator-a", world.a.tenant_id), json={"page": 1, "page_size": 20}
    )

    assert response.status_code == 422
    missing = {error["loc"][-1] for error in response.json()["details"]["fields"]}
    assert missing == {"sort", "direction"}


async def test_unknown_draft_ids_do_not_leak_through_filters(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    page = await _search(client, auth, world.a.tenant_id, study_id=str(uuid4()))

    assert (page["items"], page["total"], page["page"], page["counts"]) == ([], 0, 1, {})
