# Publications API (NRC-14): scheduling, DST handling, version-checked commands, the fail-closed
# approval seam and the emergency pause. Meta and NRC-12's guard are faked
# (tests/publication_world.py).

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import Row, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.core.errors import ApprovalNotFreshError
from app.models import Job, OutboxEvent, PolicyBundle, StudySnapshot
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel
from app.models.publications import PUBLICATION_JOB_KIND
from app.services.approval_placement import DispatchPlacement
from app.services.channel_capabilities import x as x_record
from app.services.publications import PUBLICATION_EVENT
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import AuthHeaders, Sessions, World, bind_test_tenant
from tests.publication_world import (
    MANIFEST,
    PUBLICATIONS,
    FakeGuard,
    FakeMedia,
    FakeMeta,
    Scene,
)
from tests.social_world import Api, add_account

NEW_YORK = ZoneInfo("America/New_York")


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def guard_box(guard: FakeGuard) -> list[FakeGuard | None]:
    # A box, so a test can take the guard away (NRC-12 not wired) after the client is built.
    return [guard]


@pytest.fixture
def settings_box() -> list[Settings]:
    return [get_settings()]


@pytest.fixture
def app_overrides(
    guard_box: list[FakeGuard | None], settings_box: list[Settings]
) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: lambda: guard_box[0], get_settings: lambda: settings_box[0]}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    guard: FakeGuard,
) -> Scene:
    built = Scene(client, auth, connection, world, sessions, guard, FakeMeta(), FakeMedia())
    await built.build()
    return built


def _upcoming(rule: Callable[[int], datetime]) -> datetime:
    # The next occurrence (this year or next) of a yearly New York wall time.
    now = datetime.now(NEW_YORK).replace(tzinfo=None)
    for year in (now.year, now.year + 1):
        candidate = rule(year)
        if candidate > now + timedelta(days=1):
            return candidate
    raise AssertionError("no upcoming date")


def _nth_sunday(year: int, month: int, n: int, hour: int, minute: int) -> datetime:
    # A wall-clock time; its zone is applied by the code under test.
    first = datetime(year, month, 1, hour, minute)  # noqa: DTZ001
    offset = (6 - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


# job_id is nullable since NRC-4's domain events; publication events always carry their job.
EventRow = Row[dict[str, object], UUID | None, datetime]


async def _events(connection: AsyncConnection, world: World) -> Sequence[EventRow]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(
        select(OutboxEvent.payload, OutboxEvent.job_id, OutboxEvent.available_at)
        .where(OutboxEvent.event_type == PUBLICATION_EVENT)
        .order_by(OutboxEvent.created_at)
    )
    return rows.all()


async def test_publish_now_records_publication_attempt_job_and_event_before_answering(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)

    response = await scene.post(scene.body(creative, approval))

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["state"] == "QUEUED"
    assert body["version"] == 1
    assert body["approval_manifest_hash"] == MANIFEST
    assert body["permalink_url"] is None
    assert [a["state"] for a in body["attempts"]] == ["QUEUED"]
    assert response.headers["etag"] == '"1"'
    assert response.headers["location"].endswith(f"/publications/{body['publication_id']}")
    assert scene.guard.calls == [approval]
    events = await _events(connection, world)
    assert len(events) == 1
    assert events[0].payload == {
        "publication_id": body["publication_id"],
        "attempt_id": body["attempts"][0]["attempt_id"],
        "schedule_version": 1,
    }
    job_kind = await connection.scalar(select(Job.kind).where(Job.id == events[0].job_id))
    assert job_kind == PUBLICATION_JOB_KIND
    # The carrier job is internal: the generation jobs API does not show (or cancel) it.
    job = await scene.client.get(f"/v1/marketing/jobs/{events[0].job_id}", headers=scene.headers())
    assert job.status_code == 404


async def test_a_scheduled_post_keeps_the_local_choice_and_is_due_at_the_utc_instant(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    local = (datetime.now(NEW_YORK) + timedelta(days=3)).replace(
        hour=9, minute=30, second=0, microsecond=0, tzinfo=None
    )
    published = await scene.publish(
        schedule={
            "publish_now": False,
            "scheduled_local_time": local.isoformat(),
            "timezone": "America/New_York",
        }
    )

    expected = local.replace(tzinfo=NEW_YORK).astimezone(UTC)
    assert published["state"] == "SCHEDULED"
    assert published["scheduled_local_time"] == local.isoformat()
    assert published["timezone"] == "America/New_York"
    assert datetime.fromisoformat(published["dispatch_at"]) == expected
    events = await _events(connection, world)
    assert events[0].available_at == expected


@pytest.mark.parametrize(
    ("rule", "reason"),
    [
        # Second Sunday of March, 02:30: clocks jump from 02:00 to 03:00.
        (lambda year: _nth_sunday(year, 3, 2, 2, 30), "NONEXISTENT_LOCAL_TIME"),
        # First Sunday of November, 01:30: happens twice.
        (lambda year: _nth_sunday(year, 11, 1, 1, 30), "AMBIGUOUS_LOCAL_TIME"),
    ],
)
async def test_a_local_time_inside_a_dst_change_is_refused(
    scene: Scene, settings_box: list[Settings], rule: Callable[[int], datetime], reason: str
) -> None:
    # The next DST change can be up to a year away.
    settings_box[0] = get_settings().model_copy(update={"publication_max_schedule_days": 365})
    local = _upcoming(rule)
    creative = await scene.creative()
    approval = await scene.approve(creative)

    response = await scene.post(
        scene.body(
            creative,
            approval,
            schedule={
                "publish_now": False,
                "scheduled_local_time": local.isoformat(),
                "timezone": "America/New_York",
            },
        )
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "SCHEDULE_TIME_INVALID"
    assert response.json()["details"]["reason"] == reason


@pytest.mark.parametrize(
    ("schedule", "reason"),
    [
        (
            {
                "publish_now": False,
                "scheduled_local_time": "2027-01-10T09:00:00",
                "timezone": "Mars/Base",
            },
            "UNKNOWN_TIMEZONE",
        ),
        (
            {
                "publish_now": False,
                "scheduled_local_time": "2020-01-10T09:00:00",
                "timezone": "UTC",
            },
            "TOO_SOON",
        ),
        (
            {
                "publish_now": False,
                "scheduled_local_time": "2099-01-10T09:00:00",
                "timezone": "UTC",
            },
            "TOO_FAR",
        ),
    ],
)
async def test_unusable_schedule_times_are_refused_with_a_reason(
    scene: Scene, schedule: dict[str, object], reason: str
) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)

    response = await scene.post(scene.body(creative, approval, schedule=schedule))

    assert response.status_code == 422, response.text
    assert response.json()["details"]["reason"] == reason


@pytest.mark.parametrize(
    "change",
    [
        {"publish_now": True, "scheduled_local_time": "2027-01-10T09:00:00"},
        {"publish_now": False},
        {
            "scheduled_local_time": "2027-01-10T09:00:00+00:00",
            "publish_now": False,
            "timezone": "UTC",
        },
        {"content_type": "image"},
        {"content_type": "video"},
        {"approval_manifest_hash": "NOT-A-HASH"},
        {
            "timezone": "../../etc/passwd",
            "publish_now": False,
            "scheduled_local_time": "2027-01-10T09:00:00",
        },
    ],
)
async def test_malformed_requests_are_rejected_before_anything_is_recorded(
    scene: Scene, connection: AsyncConnection, world: World, change: dict[str, object]
) -> None:
    creative = await scene.creative()
    body = {**scene.body(creative, await scene.approve(creative)), **change}

    response = await scene.post(body)

    assert response.status_code == 422, response.text
    assert await _events(connection, world) == []


async def test_without_the_approval_guard_it_is_recorded_blocked_and_nothing_is_queued(
    scene: Scene, guard_box: list[FakeGuard | None], connection: AsyncConnection, world: World
) -> None:
    guard_box[0] = None
    creative = await scene.creative()

    response = await scene.post(scene.body(creative, await scene.approve(creative)))

    assert response.status_code == 202, response.text
    assert response.json()["state"] == "BLOCKED"
    assert response.json()["state_code"] == "APPROVAL_GUARD_UNAVAILABLE"
    assert await _events(connection, world) == []
    retry = await scene.client.post(
        f"{PUBLICATIONS}/{response.json()['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": '"1"'}),
    )
    assert retry.status_code == 409
    assert retry.json()["details"]["reason"] == "APPROVAL_GUARD_UNAVAILABLE"


async def test_a_retried_request_returns_the_original_and_a_reused_key_is_refused(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative()
    body = scene.body(creative, await scene.approve(creative))
    key = uuid4().hex

    first = await scene.post(body, key=key)
    again = await scene.post(body, key=key)
    other = await scene.post({**body, "content_type": "text", "publish_now": True}, key=key)
    reused = await scene.post({**body, "channel_account_id": str(uuid4())}, key=key)

    assert first.status_code == again.status_code == 202
    assert again.headers["idempotent-replayed"] == "true"
    assert again.json()["publication_id"] == first.json()["publication_id"]
    assert other.json()["publication_id"] == first.json()["publication_id"]
    assert reused.status_code == 409
    assert reused.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(await _events(connection, world)) == 1


async def test_a_second_publication_of_the_same_version_to_the_same_page_is_refused(
    scene: Scene,
) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)
    first = await scene.post(scene.body(creative, approval))

    second = await scene.post(scene.body(creative, approval))

    assert second.status_code == 409
    assert second.json()["code"] == "PUBLICATION_EXISTS"
    assert second.json()["details"]["publication_id"] == first.json()["publication_id"]


async def test_a_stale_approval_is_refused_with_the_guards_reasons(scene: Scene) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)
    scene.guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["CONTENT_CHANGED"]})

    response = await scene.post(scene.body(creative, approval))

    assert response.status_code == 409
    assert response.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    assert response.json()["details"] == {
        "reason": "APPROVAL_NOT_FRESH",
        "stale_reasons": ["CONTENT_CHANGED"],
    }


@pytest.mark.parametrize("field", ["creative_version", "approval_manifest_hash", "approval_id"])
async def test_an_approval_of_something_else_is_refused(scene: Scene, field: str) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)
    body = scene.body(creative, approval)
    body[field] = {
        "creative_version": 2,
        "approval_manifest_hash": "f" * 64,
        "approval_id": str(uuid4()),
    }[field]

    response = await scene.post(body)

    assert response.status_code == 409
    reason = "APPROVAL_NOT_FOUND" if field == "approval_id" else "APPROVAL_MISMATCH"
    assert response.json()["details"]["reason"] == reason


async def test_a_clearance_for_another_page_is_refused_even_if_the_guard_passed_it(
    scene: Scene,
) -> None:
    # check_approval compares the placement the guard cleared, not only what it was asked.
    assert scene.social is not None
    creative = await scene.creative()
    approval = await scene.approve(creative)
    scene.guard.cleared_placement = DispatchPlacement(Channel.FACEBOOK, scene.social.a_fb2)

    response = await scene.post(scene.body(creative, approval))

    assert response.status_code == 409, response.text
    details = response.json()["details"]
    assert details["reason"] == "APPROVAL_PLACEMENT_MISMATCH"
    assert details["fields"] == ["channel_account_id"]
    assert scene.guard.placements == [DispatchPlacement(Channel.FACEBOOK, scene.account)]
    assert await _events(scene.connection, scene.world) == []


async def test_checks_at_scheduling_refuse_unpublishable_content(scene: Scene) -> None:
    no_caption = await scene.creative(caption=None)
    edited = await scene.creative()
    patched = await scene.client.patch(
        f"/v1/marketing/creatives/{edited}",
        headers=scene.auth("creator-a", scene.tenant, **{"If-Match": '"1"'}),
        json={"caption": "Edited after the reviewer approved version 1."},
    )
    assert patched.status_code == 200, patched.text

    text_only = await scene.post(scene.body(no_caption, await scene.approve(no_caption)))
    stale = await scene.post(scene.body(edited, await scene.approve(edited)))

    assert text_only.json()["details"]["reason"] == "CAPTION_MISSING"
    assert stale.json()["details"]["reason"] == "CREATIVE_EDITED"


def _study_facts(scene: Scene, **changes: object) -> Callable[[AsyncSession], Any]:
    # The open study's snapshot facts: the seeded ones with changes applied.
    async def change(db: AsyncSession) -> None:
        await db.execute(
            update(StudySnapshot)
            .where(StudySnapshot.study_id == scene.world.a.study_id)
            .values(facts={**SYNTHETIC_FACTS, **changes})
        )

    return change


async def test_an_internal_draft_study_cannot_be_published_until_its_wording_is_approved(
    scene: Scene,
) -> None:
    # NRC-72 option B: a study without approved claims (an imported internal draft) is refused
    # at scheduling; once its claims are approved the same approval schedules.
    creative = await scene.creative()
    approval = await scene.approve(creative)
    await scene.owner(_study_facts(scene, approved_claims=[], approved_claim_records=[]))

    refused = await scene.post(scene.body(creative, approval))
    await scene.owner(_study_facts(scene))
    allowed = await scene.post(scene.body(creative, approval))

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    assert refused.json()["details"] == {
        "reason": "STUDY_NOT_READY",
        "missing": ["approved_claims"],
    }
    assert allowed.status_code == 202, allowed.text


# Made-up eClinPro rows (never the real export): one study with no approved claims.
DRAFT_CSV = (
    "External Ref,Title,Recruitment Status,Condition,Eligibility Summary,Sites,"
    "Approved Claims,Required Disclosures,Protocol Number,Sponsor,Recruitment Starts At,"
    "Compensation Statement,Contact URL,Min Age,Max Age\n"
    'ECP-309901,Migraine study,Recruiting,migraine,Adults 18 to 65.,"NRC Orlando; NRC Tampa",'
    ",voluntary: Taking part is voluntary.,MIG-901,Synthetic Pharma,2026-12-01,none,none,18,65\n"
)


async def test_a_study_imported_from_a_csv_without_claims_cannot_be_published(
    scene: Scene,
) -> None:
    # NRC-72 option B end to end: the committed import makes an internal draft, and a creative
    # approved for it is refused at scheduling with what the study still lacks.
    # admin-a is an admin in the publishing world already (social_world seeds it).
    admin = scene.auth("admin-a", scene.tenant)
    imported = await scene.client.post(
        "/v1/marketing/studies/import",
        headers=admin,
        json={
            "csv": DRAFT_CSV,
            "approved_by": "irb.office@nrc-research.example",
            "approved_at": "2026-12-01T15:00:00+00:00",
            "commit": True,
        },
    )
    assert imported.status_code == 200, imported.text
    report = imported.json()
    [row] = report["rows"]
    study = await scene.client.get(f"/v1/marketing/studies/{row['study_id']}", headers=admin)

    creative = await scene.creative(study_id=UUID(row["study_id"]))
    refused = await scene.post(scene.body(creative, await scene.approve(creative)))

    assert (report["committed"], report["internal_drafts"]) == (True, 1)
    assert (row["result"], row["internal_draft"], row["missing_wording"]) == (
        "created",
        True,
        ["approved_claims"],
    )
    assert study.status_code == 200, study.text
    assert (study.json()["internal_draft"], study.json()["missing_wording"]) == (
        True,
        ["approved_claims"],
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    assert refused.json()["details"] == {
        "reason": "STUDY_NOT_READY",
        "missing": ["approved_claims"],
    }
    assert await _events(scene.connection, scene.world) == []


async def test_media_without_a_usable_authorization_is_refused(scene: Scene) -> None:
    missing = await scene.add_upload(reference=None)
    other_channel = await scene.add_upload(channels=[])
    expired = await scene.add_upload(expires_at=datetime.now(UTC) - timedelta(days=1))
    video_as_image = await scene.add_upload(mime_type="video/mp4")
    too_large = await scene.add_upload(size_bytes=10 * 1024 * 1024 + 1)
    reasons = []
    for asset in (missing, other_channel, expired, video_as_image, too_large):
        creative = await scene.creative(post_format="feed_image")
        response = await scene.post(
            scene.body(
                creative,
                await scene.approve(creative, 1, asset),
                content_type="image",
                asset_id=asset,
            )
        )
        assert response.status_code == 409, response.text
        reasons.append(response.json()["details"]["reason"])

    assert reasons == [
        "MEDIA_NOT_AUTHORIZED",
        "MEDIA_NOT_AUTHORIZED",
        "MEDIA_AUTHORIZATION_EXPIRED",
        "MEDIA_TYPE_MISMATCH",
        "MEDIA_TOO_LARGE",
    ]


async def test_only_publishers_with_publish_access_can_schedule(
    scene: Scene, auth: AuthHeaders, world: World
) -> None:
    creative = await scene.creative()
    body = scene.body(creative, await scene.approve(creative))
    assert scene.social is not None

    creator = await scene.post(body, sub="creator-a")
    # publisher-a2 is a publisher but in no access group: the account is not visible to them.
    outsider = await scene.post(body, sub="publisher-a2")
    other_tenant = await scene.client.post(
        PUBLICATIONS,
        headers=auth("publisher-b", world.b.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    unauthenticated = await scene.client.post(PUBLICATIONS, json=body)

    assert creator.status_code == 403
    assert outsider.status_code == 404
    assert other_tenant.status_code == 404
    assert unauthenticated.status_code == 401


async def test_instagram_takes_no_text_only_posts(scene: Scene) -> None:
    # Instagram is a publishing channel since NRC-15, but every Instagram post needs media.
    creative = await scene.creative()

    response = await scene.post(
        scene.body(creative, await scene.approve(creative), account=scene.ig_account)
    )

    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "CONTENT_TYPE_NOT_AVAILABLE"


async def test_an_x_account_is_refused_while_x_waits_for_platform_approval(scene: Scene) -> None:
    # NRC-71 routes publications to X, but the publish gate refuses X accounts while X is listed
    # in WAITING_FOR_PLATFORM_APPROVAL (no X API access yet).
    x_account = await add_account(
        scene.connection,
        scene.tenant,
        name="Synthetic X",
        channel=AccountChannel.X,
        capability_version=x_record.RECORD.version,
    )
    api = Api(scene.client, scene.auth, scene.tenant)
    assert (await api.put_account(scene.set_id, x_account)).status_code == 200
    creative = await scene.creative()

    response = await scene.post(
        scene.body(creative, await scene.approve(creative), account=x_account)
    )

    assert response.status_code == 409
    assert response.json()["details"] == {
        "reason": "ACCOUNT_NOT_PUBLISHABLE",
        "availability": "app_review_pending",
        "state": "CONNECTED",
        "connection_state": "waiting_for_platform_approval",
    }


async def test_reads_are_tenant_and_group_scoped(
    scene: Scene, auth: AuthHeaders, world: World
) -> None:
    published = await scene.publish()
    publication_id = published["publication_id"]

    mine = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    listed = await scene.client.get(f"{PUBLICATIONS}?state=QUEUED", headers=scene.headers())
    outsider = await scene.client.get(
        f"{PUBLICATIONS}/{publication_id}", headers=scene.headers("publisher-a2")
    )
    outsider_list = await scene.client.get(PUBLICATIONS, headers=scene.headers("publisher-a2"))
    other_tenant = await scene.client.get(
        f"{PUBLICATIONS}/{publication_id}", headers=auth("publisher-b", world.b.tenant_id)
    )

    assert mine.status_code == 200
    assert mine.headers["etag"] == '"1"'
    assert [p["publication_id"] for p in listed.json()["items"]] == [publication_id]
    assert outsider.status_code == 404
    assert outsider_list.json()["items"] == []
    assert other_tenant.status_code == 404


async def test_reschedule_is_version_checked_and_supersedes_the_old_schedule(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    later = (datetime.now(UTC) + timedelta(days=2)).replace(microsecond=0, tzinfo=None)
    published = await scene.publish()
    url = f"{PUBLICATIONS}/{published['publication_id']}/reschedule"
    body = {"publish_now": False, "scheduled_local_time": later.isoformat(), "timezone": "UTC"}

    missing = await scene.client.post(url, headers=scene.headers(), json=body)
    stale = await scene.client.post(url, headers=scene.headers(**{"If-Match": '"7"'}), json=body)
    moved = await scene.client.post(url, headers=scene.headers(**{"If-Match": '"1"'}), json=body)
    again = await scene.client.post(url, headers=scene.headers(**{"If-Match": '"1"'}), json=body)

    assert missing.status_code == 428
    assert stale.status_code == 412
    assert stale.json()["details"]["current_version"] == 1
    assert moved.status_code == 200, moved.text
    assert moved.json()["state"] == "SCHEDULED"
    assert moved.json()["version"] == 2
    assert datetime.fromisoformat(moved.json()["dispatch_at"]) == later.replace(tzinfo=UTC)
    assert again.status_code == 412
    versions = sorted(
        int(str(e.payload["schedule_version"])) for e in await _events(connection, world)
    )
    assert versions == [1, 2]


async def test_cancel_withdraws_an_unsent_publication_and_is_repeatable(
    scene: Scene, connection: AsyncConnection
) -> None:
    published = await scene.publish()
    url = f"{PUBLICATIONS}/{published['publication_id']}/cancel"

    cancelled = await scene.client.post(url, headers=scene.headers(**{"If-Match": '"1"'}))
    repeated = await scene.client.post(url, headers=scene.headers(**{"If-Match": '"1"'}))
    retried = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": '"2"'}),
    )

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "CANCELLED"
    assert cancelled.json()["attempts"][0]["state"] == "CANCELLED"
    assert repeated.json()["state"] == "CANCELLED"
    assert retried.status_code == 409
    job_state = await connection.scalar(select(Job.state).where(Job.kind == PUBLICATION_JOB_KIND))
    assert job_state == "CANCELLED"
    # A cancelled publication no longer holds the version/account slot.
    again = await scene.publish(creative_id=UUID(published["creative_id"]))
    assert again["state"] == "QUEUED"


async def test_reconcile_needs_an_unknown_publication(scene: Scene) -> None:
    published = await scene.publish()

    response = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={"resolution": "lookup"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "PUBLICATION_STATE_CONFLICT"


@pytest.mark.parametrize(
    "body",
    [
        {"resolution": "confirmed_published", "note": "Seen on the Page at 10:02."},
        {"resolution": "confirmed_not_published", "provider_post_id": "1_2", "note": "None there."},
        {"resolution": "confirmed_not_published"},
        {"resolution": "lookup", "provider_post_id": "not a graph id"},
    ],
)
async def test_reconcile_bodies_are_validated(scene: Scene, body: dict[str, object]) -> None:
    published = await scene.publish()

    response = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json=body,
    )

    assert response.status_code == 422


async def test_publishers_pause_and_resume_their_tenant(scene: Scene, auth: AuthHeaders) -> None:
    controls = "/v1/marketing/publishing-controls"

    paused = await scene.client.post(
        f"{controls}/pause", headers=scene.headers(), json={"reason": "Wrong study link found"}
    )
    seen = await scene.client.get(controls, headers=scene.auth("creator-a", scene.tenant))
    creator = await scene.client.post(
        f"{controls}/pause",
        headers=scene.auth("creator-a", scene.tenant),
        json={"reason": "Not allowed"},
    )
    resumed = await scene.client.post(f"{controls}/resume", headers=scene.headers())

    assert paused.status_code == 200, paused.text
    assert paused.json()["tenant_paused"] is True
    assert paused.json()["global_paused"] is False
    assert seen.json()["reason"] == "Wrong study link found"
    assert creator.status_code == 403
    assert resumed.json()["tenant_paused"] is False


async def test_publishing_controls_say_when_posts_are_simulated(
    scene: Scene, settings_box: list[Settings]
) -> None:
    controls = "/v1/marketing/publishing-controls"
    off = await scene.client.get(controls, headers=scene.headers())
    settings_box[0] = get_settings().model_copy(
        update={"app_env": "demo", "publishing_mode": "simulator"}
    )

    simulated = await scene.client.get(controls, headers=scene.headers())

    assert off.json()["publishing_mode"] == "off"
    assert simulated.json()["publishing_mode"] == "simulator"


async def test_a_rule_change_after_validation_refuses_scheduling(
    scene: Scene, world: World
) -> None:
    creative = await scene.creative()
    approval = await scene.approve(creative)

    async def new_policy(db: AsyncSession) -> None:
        await db.execute(
            update(PolicyBundle)
            .where(PolicyBundle.tenant_id == world.a.tenant_id)
            .values(version=PolicyBundle.version + 1)
        )

    await scene.owner(new_policy)
    response = await scene.post(scene.body(creative, approval))

    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "VALIDATION_NOT_CURRENT"
