# POST /approvals/search: the review queue the web app pages through (web PR #17).

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.main import create_app
from app.models import MembershipStudy
from app.models.enums import ApprovalDecision, Outcome, PostFormat, ValidationInputKind
from tests import approval_flow
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    World,
    app_session,
    as_role,
    owner_session,
    worker_sessions,
)
from tests.web_zod import APPROVAL_REQUEST, REVIEW_STATE, check_page
from tests.workspace_world import (
    API,
    BASE_TIME,
    add_decision,
    add_draft,
    add_image,
    add_run,
)

SEARCH = f"{API}/approvals/search"
FIRST_PAGE: dict[str, Any] = {
    "sort": "submitted_at",
    "direction": "desc",
    "page": 1,
    "page_size": 20,
}


async def _search(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant_id: UUID,
    *,
    sub: str = "reviewer-a",
    **body: Any,
) -> dict[str, Any]:
    response = await client.post(SEARCH, headers=auth(sub, tenant_id), json=FIRST_PAGE | body)
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    assert check_page(page, APPROVAL_REQUEST, REVIEW_STATE) == []
    return page


def _entries(page: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    return {(item["creative_id"], item["creative_version"]): item for item in page["items"]}


async def _queue_world(connection: AsyncConnection, world: World) -> dict[str, Any]:
    """One creative in each queue situation, in tenant A. Returns their ids and decision ids."""
    a = world.a
    now = datetime.now(UTC)
    found: dict[str, Any] = {}
    async with owner_session(connection, a.tenant_id) as db:
        found["waiting"] = await add_draft(
            db, a, caption="Taking part is voluntary.", created_at=BASE_TIME
        )
        await add_run(db, a, found["waiting"], outcome=Outcome.NEEDS_REVIEW, findings=2)
        await add_run(db, a, found["waiting"], kind=ValidationInputKind.TEXT)
        await add_run(db, a, found["waiting"], kind=ValidationInputKind.IMAGE)

        found["approved"] = await add_draft(db, a, created_at=BASE_TIME + timedelta(hours=1))
        await add_run(db, a, found["approved"])
        found["approval"] = await add_decision(
            db, a, found["approved"], reason=None, created_at=now - timedelta(hours=2)
        )

        found["edited"] = await add_draft(
            db, a, versions=2, created_at=BASE_TIME + timedelta(hours=2)
        )
        await add_run(db, a, found["edited"], version=1)
        found["edited_approval"] = await add_decision(db, a, found["edited"], version=1)
        await add_run(db, a, found["edited"], version=2)
        await add_run(db, a, found["edited"], version=2, kind=ValidationInputKind.IMAGE)

        found["rejected"] = await add_draft(db, a, created_at=BASE_TIME + timedelta(hours=3))
        await add_run(db, a, found["rejected"], outcome=Outcome.FAIL)
        found["rejection"] = await add_decision(
            db,
            a,
            found["rejected"],
            decision=ApprovalDecision.REJECT,
            reason="Overstates the benefit.",
            created_at=datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        )

        found["sent_back"] = await add_draft(
            db, a, versions=2, created_at=BASE_TIME + timedelta(hours=4)
        )
        await add_run(db, a, found["sent_back"], version=1)
        await add_decision(
            db,
            a,
            found["sent_back"],
            decision=ApprovalDecision.REQUEST_CHANGES,
            reason="Name the study site.",
            created_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        )

        # Not in the queue: a failed check, and a decision on a version with no run at all.
        failing = await add_draft(db, a)
        await add_run(db, a, failing, outcome=Outcome.FAIL)
        unchecked = await add_draft(db, a)
        await add_decision(db, a, unchecked, decision=ApprovalDecision.REJECT, reason="Empty.")
        found["left_out"] = {failing, unchecked}

        # In the closed study, where reviewer-a loses access below.
        found["closed"] = await add_draft(db, a, study_id=a.closed_study_id)
        await add_run(db, a, found["closed"])
        await add_decision(
            db, a, found["closed"], decision=ApprovalDecision.REJECT, reason="Study closed."
        )
    return found


async def test_the_queue_lists_waiting_and_decided_versions_with_their_checks(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    found = await _queue_world(connection, world)

    page = await _search(client, auth, world.a.tenant_id, sub="creator-a")

    entries = _entries(page)
    state = {key: item["state"] for key, item in entries.items()}
    assert state == {
        (str(found["waiting"]), 1): "PENDING",
        (str(found["approved"]), 1): "APPROVED",
        (str(found["edited"]), 1): "STALE",
        (str(found["edited"]), 2): "PENDING",
        (str(found["rejected"]), 1): "REJECTED",
        (str(found["sent_back"]), 1): "CHANGES_REQUESTED",
        (str(found["closed"]), 1): "REJECTED",
    }
    assert page["counts"] == {
        "PENDING": 2,
        "APPROVED": 1,
        "STALE": 1,
        "REJECTED": 2,
        "CHANGES_REQUESTED": 1,
    }
    assert page["total"] == 7
    waiting = entries[(str(found["waiting"]), 1)]
    assert waiting["approval_id"] == f"{found['waiting']}:v1"
    assert waiting["validation"]["outcome"] == "NEEDS_REVIEW"
    assert waiting["validation"]["is_current"] is True
    assert waiting["validation"]["open_findings"] == 2
    assert (waiting["decided_by"], waiting["decided_at"], waiting["reason"]) == (None, None, None)
    assert waiting["caption"] == "Taking part is voluntary."
    assert waiting["channel_label"] == "Facebook · Story image"
    assert waiting["submitted_by"] == "creator-a"
    assert waiting["submitted_at"] == "2026-12-01T09:00:00Z"
    assert waiting["due_at"] is None
    assert waiting["is_own"] is True
    approved = entries[(str(found["approved"]), 1)]
    assert approved["approval_id"] == str(found["approval"])
    assert approved["decided_by"] == "reviewer-a"
    assert approved["caption"] == ""
    assert approved["validation"]["outcome"] == "PASS"
    stale = entries[(str(found["edited"]), 1)]
    assert stale["approval_id"] == str(found["edited_approval"])
    assert stale["validation"]["is_current"] is False
    rejected = entries[(str(found["rejected"]), 1)]
    assert (rejected["reason"], rejected["decided_at"]) == (
        "Overstates the benefit.",
        "2026-12-04T12:00:00Z",
    )
    assert rejected["validation"]["outcome"] == "FAIL"
    assert not {key for key in entries if UUID(key[0]) in found["left_out"]}


async def test_filters_narrow_the_queue_but_counts_ignore_the_state_filter(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    found = await _queue_world(connection, world)
    tenant = world.a.tenant_id

    async def keys(**body: Any) -> set[tuple[str, int]]:
        return set(_entries(await _search(client, auth, tenant, sub="creator-a", **body)))

    waiting = await _search(client, auth, tenant, sub="creator-a", state=["PENDING"])
    assert set(_entries(waiting)) == {(str(found["waiting"]), 1), (str(found["edited"]), 2)}
    assert waiting["total"] == 2
    assert waiting["counts"]["REJECTED"] == 2
    assert await keys(validation=["STALE"]) == {
        (str(found["edited"]), 1),
        (str(found["sent_back"]), 1),
    }
    assert await keys(validation=["FAIL"]) == {(str(found["rejected"]), 1)}
    assert await keys(decided_from="2026-12-03", state=["REJECTED", "CHANGES_REQUESTED"]) == {
        (str(found["rejected"]), 1),
        (str(found["closed"]), 1),
    }
    assert await keys(submitted_to="2026-12-01", state=["PENDING"]) == {
        (str(found["waiting"]), 1),
        (str(found["edited"]), 2),
    }
    assert await keys(submitted_from="2026-12-02", state=["PENDING"]) == set()
    assert await keys(due_before="2027-01-01T00:00:00Z") == set()
    assert await keys(q="VOLUNTARY") == {(str(found["waiting"]), 1)}
    assert await keys(q=str(found["approved"])[:13]) == {(str(found["approved"]), 1)}
    assert await keys(q="priya") == await keys()
    assert await keys(exclude_own=True) == set()


async def test_is_own_follows_the_versions_authors_and_image_generator(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        co_written = await add_draft(db, a, versions=2, version_authors=["reviewer-a"])
        await add_run(db, a, co_written, version=2)
        await add_run(db, a, co_written, version=2, kind=ValidationInputKind.IMAGE)
        illustrated = await add_draft(db, a, post_format=PostFormat.FEED_IMAGE)
        await add_run(db, a, illustrated)
        await add_run(db, a, illustrated, kind=ValidationInputKind.IMAGE)
        await add_image(db, a, illustrated, generated_by="reviewer-a")
        clean = await add_draft(db, a)
        await add_run(db, a, clean)
        await add_run(db, a, clean, kind=ValidationInputKind.IMAGE)

    page = await _search(client, auth, a.tenant_id)
    others = await _search(client, auth, a.tenant_id, exclude_own=True)

    own = {UUID(item["creative_id"]): item["is_own"] for item in page["items"]}
    assert own == {co_written: True, illustrated: True, clean: False}
    assert [item["creative_id"] for item in others["items"]] == [str(clean)]
    assert _entries(page)[(str(co_written), 2)]["submitted_by"] == "reviewer-a"


@pytest.mark.parametrize("post_format", [PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE])
async def test_an_image_format_waits_for_review_only_once_its_image_is_checked(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_format: PostFormat,
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        unchecked = await add_draft(db, a, post_format=post_format)
        await add_run(db, a, unchecked)
        await add_image(db, a, unchecked)
        checked = await add_draft(db, a, post_format=post_format)
        await add_run(db, a, checked)
        await add_image(db, a, checked)
        await add_run(db, a, checked, kind=ValidationInputKind.IMAGE)

    page = await _search(client, auth, a.tenant_id, state=["PENDING"])

    assert set(_entries(page)) == {(str(checked), 1)}


async def test_sorts_with_approval_id_tiebreak_and_pages(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        made = []
        for index in range(11):
            creative = await add_draft(db, a, created_at=BASE_TIME + timedelta(minutes=index))
            await add_run(db, a, creative)
            await add_run(db, a, creative, kind=ValidationInputKind.IMAGE)
            made.append(creative)

    newest = await _search(client, auth, a.tenant_id, page_size=10)
    last = await _search(client, auth, a.tenant_id, page_size=10, page=4)
    by_id = await _search(client, auth, a.tenant_id, sort="creative_id", direction="asc")
    by_due = await _search(client, auth, a.tenant_id, sort="due_at", direction="desc")

    assert [item["creative_id"] for item in newest["items"]] == [str(c) for c in made[::-1][:10]]
    assert (last["page"], [item["creative_id"] for item in last["items"]]) == (2, [str(made[0])])
    assert [item["creative_id"] for item in by_id["items"]] == sorted(str(c) for c in made)
    assert [item["approval_id"] for item in by_due["items"]] == sorted(f"{c}:v1" for c in made)


async def test_the_queue_shows_only_the_callers_tenant_and_studies(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    found = await _queue_world(connection, world)
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            delete(MembershipStudy).where(
                MembershipStudy.user_sub == "reviewer-a",
                MembershipStudy.study_id == world.a.closed_study_id,
            )
        )

    reviewer = await _search(client, auth, world.a.tenant_id)
    tenant_b = await _search(client, auth, world.b.tenant_id, sub="creator-b")
    foreign = await client.post(
        SEARCH, headers=auth("creator-b", world.a.tenant_id), json=FIRST_PAGE
    )

    assert (str(found["closed"]), 1) not in _entries(reviewer)
    assert reviewer["counts"]["REJECTED"] == 1
    assert (tenant_b["items"], tenant_b["total"], tenant_b["counts"]) == ([], 0, {})
    assert foreign.status_code == 403


async def test_queue_search_needs_a_token_and_no_idempotency_key(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    anonymous = await client.post(
        SEARCH, headers={"X-Tenant-Id": str(world.a.tenant_id)}, json=FIRST_PAGE
    )
    plain = await client.post(
        SEARCH, headers=auth("reviewer-a", world.a.tenant_id), json=FIRST_PAGE
    )
    operation = create_app().openapi()["paths"][SEARCH]["post"]

    assert anonymous.status_code == 401
    assert plain.status_code == 200
    assert "Idempotency-Key" not in {p["name"] for p in operation.get("parameters", [])}
    assert operation["operationId"] == "search_approvals"


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"page_size": 100}, "page_size"),
        ({"page": -1}, "page"),
        ({"sort": "state"}, "sort"),
        ({"state": ["WAITING"]}, "state"),
        ({"validation": ["NOT_RUN"]}, "validation"),
        ({"due_before": "soon"}, "due_before"),
        ({"decided_from": "04/12/2026"}, "decided_from"),
        ({"exclude_own": "maybe"}, "exclude_own"),
        ({"view": "waiting"}, "view"),
    ],
)
async def test_bad_queue_searches_are_refused_with_the_field(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, change: dict[str, Any], field: str
) -> None:
    response = await client.post(
        SEARCH, headers=auth("reviewer-a", world.a.tenant_id), json=FIRST_PAGE | change
    )

    assert response.status_code == 422, response.text
    errors = response.json()["details"]["fields"]
    assert field in {str(part) for error in errors for part in error["loc"]}


async def test_submitted_range_must_be_in_order(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        SEARCH,
        headers=auth("reviewer-a", world.a.tenant_id),
        json=FIRST_PAGE | {"submitted_from": "2026-12-05", "submitted_to": "2026-12-01"},
    )

    assert response.status_code == 422


# ---- Against decisions made through the API (NRC-12), not inserted rows.


@pytest.fixture
async def review_accounts(connection: AsyncConnection, world: World) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(approval_flow.review_accounts(world.a.tenant_id))


async def test_the_queue_agrees_with_the_approval_history(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    review_accounts: None,
) -> None:
    a = world.a
    creative = await approval_flow.create_creative(client, auth, a)
    worker = worker_sessions(connection)
    for kind in ("brief", "text"):
        await approval_flow.validate(client, auth, a.tenant_id, creative["id"], 1, kind, worker)
    await as_role(connection, APP_ROLE)
    async with app_session(connection) as db:
        await bind_tenant(db, a.tenant_id)
        asset_id, checksum = await approval_flow.add_image(db, a, creative["id"], 1)
        db.add(
            approval_flow.image_run(
                a, creative["id"], 1, checksum, pin=await approval_flow.image_pin(db, asset_id)
            )
        )
        await db.commit()

    before = _entries(await _search(client, auth, a.tenant_id))
    view = await approval_flow.get_manifest(client, auth, a.tenant_id, creative["id"])
    decided = await approval_flow.decide(client, auth, a.tenant_id, view)
    assert decided.status_code == 201, decided.text
    after = _entries(await _search(client, auth, a.tenant_id))
    history = await approval_flow.history(client, auth, a.tenant_id, creative["id"])
    edited = await approval_flow.edit(client, auth, a.tenant_id, creative["id"], 1)
    assert edited.status_code == 200, edited.text
    stale = _entries(await _search(client, auth, a.tenant_id))
    stale_history = await approval_flow.history(client, auth, a.tenant_id, creative["id"])

    key = (creative["id"], 1)
    assert view["approvable"] is True
    assert before[key]["state"] == "PENDING"
    assert before[key]["is_own"] is False
    assert after[key]["state"] == history["effective"]["state"] == "APPROVED"
    assert after[key]["approval_id"] == decided.json()["approval_id"]
    assert (
        after[key]["validation"]["run_id"]
        == view["manifest"]["validation_runs"][0]["validation_run_id"]
    )
    assert stale[key]["state"] == stale_history["effective"]["state"] == "STALE"
    # The edit made version 2, which has no runs yet: not in the queue until it is checked.
    assert (creative["id"], 2) not in stale


async def test_an_image_text_run_leaves_an_approval_decided_and_a_new_brief_run_does_not(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    # The gate leaves image_text out of the manifest, so its run can't make an approval stale.
    # Found in the staging smoke of #81 on 4d1d0c9: a fresh approval showed as Out of date.
    a = world.a
    async with owner_session(connection, a.tenant_id) as db:
        kept = await add_draft(db, a)
        await add_run(db, a, kept)
        await add_run(db, a, kept, kind=ValidationInputKind.IMAGE_TEXT)
        await add_decision(db, a, kept)
        await add_run(db, a, kept, kind=ValidationInputKind.IMAGE_TEXT)

        rechecked = await add_draft(db, a)
        await add_run(db, a, rechecked, created_at=BASE_TIME)
        await add_decision(db, a, rechecked)
        await add_run(db, a, rechecked, created_at=BASE_TIME + timedelta(hours=1))

    entries = _entries(await _search(client, auth, a.tenant_id))

    assert entries[(str(kept), 1)]["state"] == "APPROVED"
    assert entries[(str(rechecked), 1)]["state"] == "STALE"
