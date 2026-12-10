# NRC-12 ads: "Post for ad?" and the optional IRB approval on an approval. Stored on
# the approval row, outside the manifest and its hash; never blocks an approval.

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.deps import get_request_time
from app.db.session import bind_tenant
from app.models import Approval, Membership, MembershipStudy
from app.services import approvals
from app.services.approvals import review_date
from tests.approval_flow import (
    API,
    PLACEMENT,
    add_image,
    create_creative,
    decide,
    edit,
    get_manifest,
    history,
    image_pin,
    image_run,
    review_accounts,
    validate,
)
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    World,
    app_session,
    as_role,
    bind_test_tenant,
    owner_session,
    worker_sessions,
)

SEARCH = f"{API}/approvals/search"
# A synthetic IRB approval of the demo hypertension study's ad.
IRB = {
    "reference": "IRB-2026-0412",
    "board_name": "Synthetic Regional Research Ethics Board",
    "approval_date": "2026-11-20",
    "note": "Approved for paid placement on Facebook through 31 March 2027.",
}
NO_IRB_COLUMNS = (False, None, None, None, None)


@dataclass
class Clock:
    # The request clock: fixed per test, so "today" can't move during it.
    now: datetime = field(default_factory=lambda: datetime.now(UTC))


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def app_overrides(clock: Clock) -> dict[Callable[..., object], Callable[..., object]]:
    async def request_time() -> datetime:
        return clock.now

    return {get_request_time: request_time}


@pytest.fixture(autouse=True)
async def review_setup(connection: AsyncConnection, world: World) -> None:
    # The Pages a reviewer approves for, and a second reviewer.
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="reviewer2-a", roles=["reviewer"]))
        await db.flush()
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="reviewer2-a", study_id=world.a.study_id
            )
        )


async def _validated(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    creative_id: str,
    version: int,
) -> None:
    # The version's brief, caption and image validated, so nothing blocks approving it.
    worker = worker_sessions(connection)
    for kind in ("brief", "text"):
        await validate(client, auth, world.a.tenant_id, creative_id, version, kind, worker)
    await as_role(connection, APP_ROLE)
    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        asset_id, checksum = await add_image(db, world.a, creative_id, version)
        pin = await image_pin(db, asset_id)
        db.add(image_run(world.a, creative_id, version, checksum, pin=pin))
        await db.commit()


async def _ready(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> tuple[dict[str, Any], dict[str, Any]]:
    creative = await create_creative(client, auth, world.a)
    await _validated(client, auth, connection, world, creative["id"], 1)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    assert view["approvable"], view["blockers"]
    return creative, view


async def _stored(connection: AsyncConnection, world: World) -> list[tuple[object, ...]]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(
        select(
            Approval.approver_sub,
            Approval.creative_version,
            Approval.post_for_ad,
            Approval.irb_reference,
            Approval.irb_board_name,
            Approval.irb_approval_date,
            Approval.irb_note,
        ).order_by(Approval.sequence)
    )
    return [tuple(row) for row in rows]


async def _approval_count(connection: AsyncConnection, world: World) -> int:
    await bind_test_tenant(connection, world.a.tenant_id)
    return int(await connection.scalar(select(func.count()).select_from(Approval)) or 0)


# ---- Recording the answer.


async def test_an_approval_without_the_post_for_ad_answer_works_as_before(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative, view = await _ready(client, auth, connection, world)

    response = await decide(client, auth, world.a.tenant_id, view)
    record = await history(client, auth, world.a.tenant_id, creative["id"])

    assert response.status_code == 201, response.text
    approval = response.json()
    assert (approval["post_for_ad"], approval["irb"]) == (False, None)
    assert approval["manifest_sha256"] == view["manifest_sha256"]
    assert (record["items"][0]["post_for_ad"], record["items"][0]["irb"]) == (False, None)
    assert await _stored(connection, world) == [("reviewer-a", 1, *NO_IRB_COLUMNS)]


async def test_a_post_for_ad_approval_keeps_the_irb_details_with_the_reviewer_and_version(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative, view = await _ready(client, auth, connection, world)

    response = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB)
    record = await history(client, auth, world.a.tenant_id, creative["id"])
    queue = await client.post(
        SEARCH,
        headers=auth("reviewer-a", world.a.tenant_id),
        json={"sort": "submitted_at", "direction": "desc", "page": 1, "page_size": 20},
    )
    clearance = await _dispatch(connection, world, response.json()["approval_id"])

    assert response.status_code == 201, response.text
    approval = response.json()
    assert (approval["post_for_ad"], approval["irb"]) == (True, IRB)
    [item] = record["items"]
    assert (item["post_for_ad"], item["irb"]) == (True, IRB)
    assert await _stored(connection, world) == [
        (
            "reviewer-a",
            1,
            True,
            IRB["reference"],
            IRB["board_name"],
            date(2026, 11, 20),
            IRB["note"],
        )
    ]
    # Outside the manifest: the hash the reviewer was shown is the one recorded and dispatched.
    assert approval["manifest"] == view["manifest"]
    assert approval["manifest_sha256"] == view["manifest_sha256"]
    assert "post_for_ad" not in str(approval["manifest"])
    assert clearance.manifest_sha256 == view["manifest_sha256"]
    assert queue.status_code == 200, queue.text
    [entry] = queue.json()["items"]
    assert (entry["approval_id"], entry["post_for_ad"]) == (approval["approval_id"], True)


async def _dispatch(
    connection: AsyncConnection, world: World, approval_id: str
) -> approvals.DispatchClearance:
    # The publication path's guard: it never looks at the post-for-ad answer.
    async with app_session(connection) as db:
        await bind_tenant(db, world.a.tenant_id)
        return await approvals.assert_dispatch_allowed(
            db, world.a.tenant_id, UUID(approval_id), placement=PLACEMENT
        )


async def test_a_post_for_ad_without_irb_details_is_approved(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, view = await _ready(client, auth, connection, world)

    response = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True)

    assert response.status_code == 201, response.text
    assert (response.json()["post_for_ad"], response.json()["irb"]) == (True, None)
    assert await _stored(connection, world) == [("reviewer-a", 1, True, None, None, None, None)]


@pytest.mark.parametrize(
    ("irb", "stored"),
    [
        pytest.param(
            {
                "reference": "  IRB-2026-0412 \t",
                "board_name": "   ",
                "note": "\n  Paid placement approved.  \n",
            },
            {
                "reference": "IRB-2026-0412",
                "board_name": None,
                "approval_date": None,
                "note": "Paid placement approved.",
            },
            id="trimmed-and-blank-to-null",
        ),
        pytest.param({"reference": " ", "board_name": "", "note": "\n"}, None, id="all-blank"),
        pytest.param({}, None, id="empty-block"),
    ],
)
async def test_irb_text_is_trimmed_and_blank_becomes_null(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    irb: dict[str, Any],
    stored: dict[str, Any] | None,
) -> None:
    _, view = await _ready(client, auth, connection, world)

    response = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=irb)

    assert response.status_code == 201, response.text
    assert response.json()["irb"] == stored


# ---- The approval date and the review date.


async def test_an_irb_approval_dated_on_the_review_date_is_accepted(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    clock: Clock,
) -> None:
    _, view = await _ready(client, auth, connection, world)
    today = clock.now.date().isoformat()

    response = await decide(
        client, auth, world.a.tenant_id, view, post_for_ad=True, irb={"approval_date": today}
    )

    assert response.status_code == 201, response.text
    assert response.json()["irb"]["approval_date"] == today


async def test_an_irb_approval_dated_after_the_review_date_is_refused(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    clock: Clock,
) -> None:
    _, view = await _ready(client, auth, connection, world)
    tomorrow = (clock.now.date() + timedelta(days=1)).isoformat()

    response = await decide(
        client, auth, world.a.tenant_id, view, post_for_ad=True, irb={"approval_date": tomorrow}
    )

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["details"]["fields"] == [
        {
            "loc": ["body", "irb", "approval_date"],
            "msg": "must be on or before the review date (the UTC date of the decision)",
            "type": "irb_date_in_future",
        }
    ]
    assert await _approval_count(connection, world) == 0


def test_the_review_date_is_the_utc_date_of_the_decision() -> None:
    india = timezone(timedelta(hours=5, minutes=30))

    # 02:00 on 9 December in India is still 8 December in UTC.
    assert review_date(datetime(2026, 12, 9, 2, 0, tzinfo=india)) == date(2026, 12, 8)
    assert review_date(datetime(2026, 12, 8, 23, 59, tzinfo=UTC)) == date(2026, 12, 8)


# ---- Refused bodies (checked before anything is read).


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"irb": IRB}, id="irb-without-post-for-ad"),
        pytest.param({"post_for_ad": False, "irb": IRB}, id="irb-with-post-for-ad-false"),
        pytest.param(
            {"decision": "REJECT", "reason": "Not for this audience.", "post_for_ad": True},
            id="post-for-ad-on-reject",
        ),
        pytest.param(
            {
                "decision": "REQUEST_CHANGES",
                "reason": "Remove the outcome claim.",
                "post_for_ad": True,
                "irb": IRB,
            },
            id="irb-on-request-changes",
        ),
        pytest.param({"post_for_ad": "true"}, id="post-for-ad-not-a-boolean"),
        pytest.param(
            {"post_for_ad": True, "irb": {"approval_date": "2026-02-30"}}, id="no-such-day"
        ),
        pytest.param({"post_for_ad": True, "irb": {"approval_date": "20/11/2026"}}, id="not-iso"),
        pytest.param(
            {"post_for_ad": True, "irb": {"approval_date": "2026-11-20T00:00:00"}}, id="a-date-time"
        ),
        pytest.param({"post_for_ad": True, "irb": {"approval_date": 1763596800}}, id="a-timestamp"),
        pytest.param({"post_for_ad": True, "irb": {"approval_date": ""}}, id="empty-date"),
        pytest.param(
            {"post_for_ad": True, "irb": {"reference": "R" * 201}}, id="reference-too-long"
        ),
        pytest.param({"post_for_ad": True, "irb": {"note": "n" * 2001}}, id="note-too-long"),
        pytest.param(
            {"post_for_ad": True, "irb": {"reference": "IRB-1\nIRB-2"}}, id="reference-two-lines"
        ),
        pytest.param(
            {"post_for_ad": True, "irb": {"expires": "2027-03-31"}}, id="unknown-irb-field"
        ),
    ],
)
async def test_malformed_post_for_ad_answers_return_field_errors(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, extra: dict[str, Any]
) -> None:
    payload = {
        "creative_id": str(uuid4()),
        "creative_version": 1,
        "manifest_sha256": "a" * 64,
        "decision": "APPROVE",
        "expected_sequence": 0,
        **extra,
    }

    response = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=payload,
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"


# ---- A new version, and replays.


async def test_a_new_version_does_not_carry_the_irb_details_over(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative, view = await _ready(client, auth, connection, world)
    first = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB)
    assert first.status_code == 201, first.text

    edited = await edit(client, auth, world.a.tenant_id, creative["id"], 1)
    assert edited.status_code == 200, edited.text
    await _validated(client, auth, connection, world, creative["id"], 2)
    second_view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    second = await decide(client, auth, world.a.tenant_id, second_view)
    record = await history(client, auth, world.a.tenant_id, creative["id"])

    assert second_view["creative_version"] == 2
    assert "irb" not in str(second_view["manifest"])
    assert second.status_code == 201, second.text
    assert (second.json()["post_for_ad"], second.json()["irb"]) == (False, None)
    newest, oldest = record["items"]
    assert (newest["creative_version"], newest["post_for_ad"], newest["irb"]) == (2, False, None)
    assert (oldest["creative_version"], oldest["post_for_ad"], oldest["irb"]) == (1, True, IRB)
    assert oldest["fresh"] is False
    assert "CONTENT_CHANGED" in oldest["stale_reasons"]


async def test_the_same_post_for_ad_approval_sent_again_is_replayed(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, view = await _ready(client, auth, connection, world)

    first = await decide(
        client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB, key="ad-key-k1"
    )
    same_key = await decide(
        client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB, key="ad-key-k1"
    )
    new_key = await decide(
        client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB, key="ad-key-k2"
    )
    # Trimming happens before the comparison: the same details with extra spaces are the same.
    padded = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        post_for_ad=True,
        irb={**IRB, "reference": f"  {IRB['reference']}  "},
        key="ad-key-k3",
    )

    assert first.status_code == 201, first.text
    for again in (same_key, new_key, padded):
        assert again.status_code == 201, again.text
        assert again.headers["Idempotent-Replayed"] == "true"
        assert again.json()["approval_id"] == first.json()["approval_id"]
        assert again.json()["irb"] == IRB
    assert await _approval_count(connection, world) == 1


@pytest.mark.parametrize(
    ("post_for_ad", "irb"),
    [
        pytest.param(True, {**IRB, "reference": "IRB-2026-0413"}, id="other-reference"),
        pytest.param(True, {**IRB, "approval_date": "2026-11-21"}, id="other-date"),
        pytest.param(True, None, id="irb-left-out"),
        pytest.param(None, None, id="post-for-ad-left-out"),
    ],
)
async def test_the_same_approval_with_other_post_for_ad_details_is_a_conflict(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_for_ad: bool | None,
    irb: dict[str, Any] | None,
) -> None:
    _, view = await _ready(client, auth, connection, world)
    first = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB)

    again = await decide(client, auth, world.a.tenant_id, view, post_for_ad=post_for_ad, irb=irb)

    assert again.status_code == 409, again.text
    body = again.json()
    assert body["code"] == "AD_DETAILS_CONFLICT"
    assert body["details"] == {
        "approval_id": first.json()["approval_id"],
        "recorded": {"post_for_ad": True, "irb": IRB},
    }
    assert await _stored(connection, world) == [
        (
            "reviewer-a",
            1,
            True,
            IRB["reference"],
            IRB["board_name"],
            date(2026, 11, 20),
            IRB["note"],
        )
    ]


async def test_an_unmarked_approval_sent_again_as_a_post_for_ad_is_a_conflict(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, view = await _ready(client, auth, connection, world)
    first = await decide(client, auth, world.a.tenant_id, view)

    again = await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB)

    assert again.status_code == 409, again.text
    assert again.json()["details"] == {
        "approval_id": first.json()["approval_id"],
        "recorded": {"post_for_ad": False, "irb": None},
    }
    assert await _stored(connection, world) == [("reviewer-a", 1, *NO_IRB_COLUMNS)]


async def test_the_same_key_with_other_irb_details_is_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, view = await _ready(client, auth, connection, world)
    await decide(client, auth, world.a.tenant_id, view, post_for_ad=True, irb=IRB, key="ad-key-01")

    reused = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        post_for_ad=True,
        irb={**IRB, "note": "Another note."},
        key="ad-key-01",
    )

    assert reused.status_code == 409, reused.text
    assert reused.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await _approval_count(connection, world) == 1


# ---- Database guarantees.


@pytest.mark.parametrize(
    ("post_for_ad", "irb_reference", "constraint"),
    [
        pytest.param(
            False,
            "IRB-2026-0412",
            "ck_approvals_irb_only_with_post_for_ad",
            id="irb-without-post-for-ad",
        ),
        pytest.param(True, None, "ck_approvals_post_for_ad_only_on_approve", id="ad-on-rejection"),
    ],
)
async def test_the_database_refuses_inconsistent_post_for_ad_rows(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_for_ad: bool,
    irb_reference: str | None,
    constraint: str,
) -> None:
    _, view = await _ready(client, auth, connection, world)
    assert (await decide(client, auth, world.a.tenant_id, view)).status_code == 201
    await bind_test_tenant(connection, world.a.tenant_id)
    # A copy of the recorded approval as a REJECT (no expiry), with the post-for-ad columns given.
    copy = text(
        "INSERT INTO approvals (id, tenant_id, creative_id, creative_version, sequence, decision,"
        " manifest, manifest_schema, manifest_sha256, approver_sub, approver_roles, reason,"
        " adjudications, permission_policy, expires_at, post_for_ad, irb_reference)"
        " SELECT gen_random_uuid(), tenant_id, creative_id, creative_version, sequence + 1,"
        " 'REJECT', manifest, manifest_schema, manifest_sha256, approver_sub, approver_roles,"
        " 'Not for this audience.', '[]'::jsonb, permission_policy, NULL, :post_for_ad,"
        " :irb_reference FROM approvals"
    )

    with pytest.raises(DBAPIError, match=constraint):
        async with connection.begin_nested():
            await connection.execute(
                copy, {"post_for_ad": post_for_ad, "irb_reference": irb_reference}
            )
