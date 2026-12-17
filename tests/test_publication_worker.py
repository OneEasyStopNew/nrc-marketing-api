# Publication dispatch in the connector worker (NRC-14). Meta is a SIMULATED fake with scripted
# failures and NRC-12's guard is faked (the real guard runs in test_publication_approval_e2e.py);
# nothing calls the Graph API.

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.core.errors import ApprovalNotFreshError
from app.db.session import bind_tenant
from app.models import (
    ChannelAccount,
    Creative,
    Job,
    MediaUpload,
    OutboxEvent,
    PolicyBundle,
    PublicationAccountBackoff,
    SocialAccessEvent,
    StudySnapshot,
)
from app.models.channel_accounts import AccountState
from app.models.enums import Channel, PostFormat, RecruitmentStatus
from app.models.publications import PublicationState
from app.services.approval_placement import DispatchPlacement
from app.services.approvals import assert_dispatch_allowed
from app.services.providers.meta_publisher import (
    FailureKind,
    HttpMetaPublisher,
    MetaOutcomeUnknownError,
    MetaPublishError,
    ReelPhase,
)
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher
from app.services.publication_approval import APPROVAL_GUARD_WIRED
from app.services.publications import PUBLICATION_EVENT
from app.workers.common import WorkerConfigError
from app.workers.publications import (
    build_publishing,
    check_live_publishing,
    check_publishing_settings,
    repair_schedules,
)
from tests.conftest import APP_ROLE, AuthHeaders, Sessions, World, as_role, bind_test_tenant
from tests.publication_world import (
    CAPTION,
    PUBLICATIONS,
    FakeGuard,
    FakeMedia,
    FakeMeta,
    Scene,
)
from tests.publication_world import due_now as _due_now
from tests.publication_world import expire_leases as _expire_leases

NEW_YORK = ZoneInfo("America/New_York")


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def settings_box() -> list[Settings]:
    return [get_settings()]


@pytest.fixture
def app_overrides(
    guard: FakeGuard, settings_box: list[Settings]
) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: lambda: guard, get_settings: lambda: settings_box[0]}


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


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_a_text_post_is_published_with_meta_ids_and_a_confirmed_permalink(
    scene: Scene, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    published = await scene.publish()

    assert await scene.run() == 1

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert body["provider_post_id"] == next(iter(scene.meta.posts))
    assert body["permalink_url"].startswith("https://simulated-facebook.invalid/posts/")
    assert body["residual_risk"] is not None
    attempt = body["attempts"][0]
    assert attempt["state"] == "PUBLISHED"
    assert attempt["outcome_source"] == "submit"
    assert attempt["due_to_submit_ms"] is not None
    assert scene.meta.calls == ["publish_text", "post_status"]
    assert scene.meta.seen_text == [CAPTION]
    logs = caplog.text
    assert "metric=publication.due_to_submit_lag_ms" in logs
    assert "metric=publication.delivery_confirmed" in logs
    assert f"publication={published['publication_id']}" in logs
    assert "page-token-SECRET" not in logs
    # The approval guard ran at scheduling and right before sending, for this Page only.
    assert scene.guard.calls == [UUID(published["approval_id"])] * 2
    assert scene.guard.placements == [DispatchPlacement(Channel.FACEBOOK, scene.account)] * 2
    assert (body["simulated"], attempt["simulated"], body["state_code"]) == (False, False, None)


async def test_a_simulator_post_is_labelled_on_the_record_and_in_the_logs(
    scene: Scene, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    published = await scene.publish()

    await scene.run(publishing=scene.publishing(publisher=SimulatedMetaPublisher()))

    body = await _read(scene, published["publication_id"])
    assert (body["state"], body["state_code"], body["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert body["state_message"].startswith("SIMULATED: PUBLISHING_MODE=simulator (demo fallback)")
    assert body["attempts"][0]["simulated"] is True
    assert body["permalink_url"].startswith("https://simulated-facebook.invalid/")
    assert "nothing is sent to Facebook" in caplog.text
    assert f"publication={published['publication_id']}" in caplog.text


async def test_dispatch_records_the_publish_gate_outcome_and_finishes_the_carrier_job(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()

    await scene.run()

    # The worker sessions left the shared connection in the worker role.
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    actions = (
        await connection.execute(
            select(SocialAccessEvent.action, SocialAccessEvent.details).where(
                SocialAccessEvent.action.in_(["DISPATCH_ALLOWED", "DISPATCH_BLOCKED"])
            )
        )
    ).all()
    assert [(row.action, row.details["publication_ref"]) for row in actions] == [
        ("DISPATCH_ALLOWED", published["publication_id"])
    ]
    job = (
        await connection.execute(select(Job.state, Job.kind).where(Job.kind == "publication"))
    ).all()
    assert [(row.state, row.kind) for row in job] == [("SUCCEEDED", "publication")]


async def test_an_image_post_sends_a_signed_media_url_and_the_caption(scene: Scene) -> None:
    asset = await scene.add_upload()
    published = await scene.publish(content_type="image", asset_id=asset)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["provider_media_id"] is not None
    assert scene.media.signed == [f"uploads/2026/12/{asset}.png"]
    assert scene.meta.seen_urls[0].startswith("https://media.example.test/")
    assert scene.meta.seen_text == [CAPTION]


async def test_a_short_video_records_its_id_first_and_is_published_after_processing(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    asset = await scene.add_upload(mime_type="video/mp4")
    published = await scene.publish(content_type="short_video", asset_id=asset)

    await scene.run()
    processing = await _read(scene, published["publication_id"])
    await _due_now(connection, world)
    await scene.run()
    done = await _read(scene, published["publication_id"])

    assert processing["state"] == "PROCESSING"
    assert processing["permalink_url"] is None
    assert processing["attempts"][0]["provider_media_id"] is not None
    assert done["state"] == "PUBLISHED"
    assert done["permalink_url"] is not None
    assert scene.meta.calls[:3] == ["start_reel", "upload_reel", "finish_reel"]
    assert scene.meta.sends() == 1


async def _feed_video(scene: Scene) -> dict[str, Any]:
    # Scheduled as the real flow does for a feed video: approved as feed_video, published as
    # content type video. Like the Reel tests, the version itself is a plain draft (the guard is
    # faked), so the video gate is not on this path; the e2e test covers it.
    asset = await scene.add_upload(mime_type="video/mp4", width=1080, height=1080)
    creative = await scene.creative(post_format="feed_image")
    approval = await scene.approve(creative, 1, asset)
    scene.guard.allow(approval, creative, 1, asset, post_format=PostFormat.FEED_VIDEO)
    response = await scene.post(
        scene.body(creative, approval, content_type="video", asset_id=asset)
    )
    assert response.status_code == 202, response.text
    result: dict[str, Any] = response.json()
    result["asset"] = asset
    return result


async def test_a_feed_video_is_sent_once_by_signed_url_and_published_after_processing(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _feed_video(scene)

    await scene.run()
    processing = await _read(scene, published["publication_id"])
    await _due_now(connection, world)
    await scene.run()
    done = await _read(scene, published["publication_id"])

    assert published["content_type"] == "video"
    assert processing["state"] == "PROCESSING"
    assert processing["permalink_url"] is None
    # The video id is kept, and no post id: the endpoint returns none.
    assert processing["attempts"][0]["provider_media_id"] is not None
    assert processing["provider_post_id"] is None
    assert done["state"] == "PUBLISHED"
    assert scene.meta.calls[0] == "publish_video"
    assert "start_reel" not in scene.meta.calls
    assert scene.meta.sends() == 1
    assert scene.media.signed == [f"uploads/2026/12/{published['asset']}.mp4"]
    assert scene.meta.seen_text == [CAPTION]


async def test_failed_feed_video_processing_is_never_shown_as_published(scene: Scene) -> None:
    published = await _feed_video(scene)
    scene.meta.reel_status_override = ReelPhase.FAILED

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_PROCESSING_FAILED"
    assert body["published_at"] is None


async def test_a_lost_feed_video_answer_waits_for_a_person_and_is_never_resent(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    # The endpoint answers with the video id only, so a lost answer leaves nothing to look up.
    published = await _feed_video(scene)
    scene.meta.lose_answer.add("publish_video")
    scene.meta.errors["publish_video"] = [MetaOutcomeUnknownError("No answer (ReadTimeout).")]

    await scene.run()
    await _due_now(connection, world)
    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    retry = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{unknown["version"]}"'}),
    )

    assert unknown["state"] == "UNKNOWN"
    assert unknown["state_code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert retry.status_code == 409
    assert scene.meta.calls.count("publish_video") == 1


async def test_a_reel_whose_approval_expires_during_the_upload_is_not_finished(
    scene: Scene,
) -> None:
    # The approval is checked again on a fresh clock after the upload, before finish_reel.
    asset = await scene.add_upload(mime_type="video/mp4")
    published = await scene.publish(content_type="short_video", asset_id=asset)
    scene.guard.expires_at = datetime.now(UTC) + timedelta(hours=1)
    late = scene.publishing(clock=lambda: datetime.now(UTC) + timedelta(hours=2))

    await scene.run(publishing=late)

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["permalink_url"] is None
    assert scene.meta.calls == ["start_reel", "upload_reel"]
    assert scene.guard.calls == [UUID(published["approval_id"])] * 3


async def test_failed_video_processing_is_never_shown_as_published(scene: Scene) -> None:
    asset = await scene.add_upload(mime_type="video/mp4")
    published = await scene.publish(content_type="short_video", asset_id=asset)
    scene.meta.reel_status_override = ReelPhase.FAILED

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_PROCESSING_FAILED"
    assert body["permalink_url"] is None
    assert body["published_at"] is None


async def test_a_lost_answer_without_an_id_waits_for_a_person_and_is_never_resent(
    scene: Scene, connection: AsyncConnection, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    published = await scene.publish()
    scene.meta.lose_answer.add("publish_text")
    scene.meta.errors["publish_text"] = [MetaOutcomeUnknownError("No answer (ReadTimeout).")]

    await scene.run()
    await _due_now(connection, world)
    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    lookup = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={"resolution": "lookup"},
    )
    retry = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{unknown["version"]}"'}),
    )

    assert unknown["state"] == "UNKNOWN"
    assert unknown["state_code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert unknown["unknown_since"] is not None
    assert "metric=publication.outcome_unknown value=1" in caplog.text
    assert "correlation_id=" in caplog.text
    assert "publication needs operator review" in caplog.text
    assert lookup.status_code == 409
    assert lookup.json()["code"] == "RECONCILE_NEEDS_REVIEW"
    assert retry.status_code == 409
    assert scene.meta.sends() == 1

    # A person finds the post on the Page: its id is verified with Meta before it counts.
    found = next(iter(scene.meta.posts))
    confirmed = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={
            "resolution": "confirmed_published",
            "provider_post_id": found,
            "note": "Seen on the Page at 10:02 with the approved caption.",
        },
    )
    assert confirmed.status_code == 202, confirmed.text
    await scene.run()
    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert body["provider_post_id"] == found
    assert body["attempts"][0]["outcome_source"] == "operator"
    assert body["attempts"][0]["resolved_by"] == "publisher-a"
    assert scene.meta.sends() == 1


async def test_a_person_can_confirm_nothing_was_published_and_then_retry(scene: Scene) -> None:
    published = await scene.publish()
    scene.meta.errors["publish_text"] = [MetaOutcomeUnknownError("No answer (ReadTimeout).")]
    await scene.run()
    url = f"{PUBLICATIONS}/{published['publication_id']}"

    resolved = await scene.client.post(
        f"{url}/reconcile",
        headers=scene.headers(),
        json={"resolution": "confirmed_not_published", "note": "Checked the Page feed: no post."},
    )
    retried = await scene.client.post(
        f"{url}/retry", headers=scene.headers(**{"If-Match": f'"{resolved.json()["version"]}"'})
    )
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert resolved.json()["state"] == "FAILED"
    assert resolved.json()["state_code"] == "OUTCOME_CONFIRMED_NOT_PUBLISHED"
    assert retried.status_code == 202, retried.text
    assert body["state"] == "PUBLISHED"
    assert [a["number"] for a in body["attempts"]] == [2, 1]
    assert scene.meta.sends() == 2


async def test_a_lost_reel_finish_is_reconciled_by_the_recorded_video_id(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    asset = await scene.add_upload(mime_type="video/mp4")
    published = await scene.publish(content_type="short_video", asset_id=asset)
    scene.meta.lose_answer.add("finish_reel")
    scene.meta.errors["finish_reel"] = [MetaOutcomeUnknownError("No answer (ReadTimeout).")]

    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    for _ in range(3):
        await _due_now(connection, world)
        await scene.run()
    body = await _read(scene, published["publication_id"])

    assert unknown["state"] == "UNKNOWN"
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "lookup"
    assert scene.meta.calls.count("finish_reel") == 1


async def test_a_worker_crash_after_submitting_is_reconciled_never_resubmitted(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    scene.meta.errors["publish_text"] = [RuntimeError("worker killed mid-call")]

    await scene.run()
    crashed = await scene.load(published["publication_id"])
    await _expire_leases(connection, world)
    await _due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert crashed.state is PublicationState.SUBMITTING
    assert body["state"] == "UNKNOWN"
    assert body["state_code"] == "SUBMIT_INTERRUPTED"
    assert scene.meta.sends() == 1


async def test_duplicate_dispatch_events_make_one_attempt_and_one_post(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    await bind_test_tenant(connection, world.a.tenant_id)
    original = (
        await connection.execute(
            select(OutboxEvent.job_id, OutboxEvent.payload).where(
                OutboxEvent.event_type == PUBLICATION_EVENT
            )
        )
    ).one()
    for _ in range(2):
        await connection.execute(
            insert(OutboxEvent).values(
                tenant_id=world.a.tenant_id,
                job_id=original.job_id,
                event_type=PUBLICATION_EVENT,
                payload=original.payload,
                attempts=0,
            )
        )

    await scene.run()
    await _due_now(connection, world)
    await scene.run()

    assert scene.meta.sends() == 1
    assert len(await scene.attempts(published["publication_id"])) == 1
    assert (await scene.load(published["publication_id"])).state is PublicationState.PUBLISHED


async def test_a_rescheduled_publication_ignores_its_old_dispatch_event(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    later = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0, tzinfo=None)
    moved = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reschedule",
        headers=scene.headers(**{"If-Match": '"1"'}),
        json={"publish_now": False, "scheduled_local_time": later.isoformat(), "timezone": "UTC"},
    )
    assert moved.status_code == 200, moved.text

    await scene.run()

    assert scene.meta.calls == []
    assert (await scene.load(published["publication_id"])).state is PublicationState.SCHEDULED
    # The new event becomes due at the new time; early leases are handed back unchanged.
    await _due_now(connection, world)
    await scene.run(now=later.replace(tzinfo=UTC) - timedelta(minutes=5))
    assert scene.meta.calls == []
    await _due_now(connection, world)
    await scene.run(now=later.replace(tzinfo=UTC) + timedelta(seconds=2))
    assert (await scene.load(published["publication_id"])).state is PublicationState.PUBLISHED


async def test_a_cancelled_publication_is_never_dispatched(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    cancelled = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/cancel",
        headers=scene.headers(**{"If-Match": '"1"'}),
    )
    assert cancelled.status_code == 200

    await scene.run()
    repaired = await repair_schedules(scene.sessions)

    assert scene.meta.calls == []
    assert repaired == 0


async def test_a_lost_schedule_event_is_repaired_from_the_database(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    await connection.execute(text("RESET ROLE"))
    await connection.execute(delete(OutboxEvent))
    await connection.execute(text("SET LOCAL ROLE marketing_app"))

    assert await scene.run() == 0
    assert await repair_schedules(scene.sessions) == 1
    assert await repair_schedules(scene.sessions) == 0
    await scene.run()

    assert (await scene.load(published["publication_id"])).state is PublicationState.PUBLISHED
    assert scene.meta.sends() == 1


async def test_a_schedule_across_a_dst_change_fires_at_the_new_offset(
    scene: Scene, connection: AsyncConnection, world: World, settings_box: list[Settings]
) -> None:
    # 03:30 on the day New York springs forward exists (EDT, UTC-4), unlike 02:30.
    now = datetime.now(NEW_YORK)
    year = now.year if now.month < 3 else now.year + 1
    march = datetime(year, 3, 8, 3, 30, tzinfo=NEW_YORK)
    sunday = march + timedelta(days=(6 - march.weekday()) % 7)
    local = sunday.replace(tzinfo=None)
    settings_box[0] = get_settings().model_copy(update={"publication_max_schedule_days": 365})
    publication = await scene.publish(
        schedule={
            "publish_now": False,
            "scheduled_local_time": local.isoformat(),
            "timezone": "America/New_York",
        }
    )
    due = datetime.fromisoformat(publication["dispatch_at"])

    assert due == sunday.astimezone(UTC)
    assert due.utcoffset() == timedelta(0)
    assert sunday.utcoffset() == timedelta(hours=-4)
    await _due_now(connection, world)
    await scene.run(now=due - timedelta(seconds=30))
    assert scene.meta.calls == []
    await _due_now(connection, world)
    await scene.run(now=due + timedelta(seconds=1))
    assert (await scene.load(publication["publication_id"])).state is PublicationState.PUBLISHED


Change = Callable[[Scene, dict[str, Any]], Awaitable[None]]


async def _edit(scene: Scene, published: dict[str, Any]) -> None:
    response = await scene.client.patch(
        f"/v1/marketing/creatives/{published['creative_id']}",
        headers=scene.auth("creator-a", scene.tenant, **{"If-Match": '"1"'}),
        json={"caption": "Changed after approval."},
    )
    assert response.status_code == 200, response.text


async def _close_study(scene: Scene, published: dict[str, Any]) -> None:
    async def change(db: AsyncSession) -> None:
        study = await db.scalar(
            select(Creative.study_id).where(Creative.id == UUID(published["creative_id"]))
        )
        snapshot = await db.scalar(select(StudySnapshot).where(StudySnapshot.study_id == study))
        assert snapshot is not None
        await db.execute(
            update(StudySnapshot)
            .where(StudySnapshot.id == snapshot.id)
            .values(recruitment_status=RecruitmentStatus.CLOSED)
        )

    await scene.owner(change)


async def _draft_study(scene: Scene, published: dict[str, Any]) -> None:
    # NRC-72 option B: the study's facts lose their required disclosures (an internal draft).
    async def change(db: AsyncSession) -> None:
        study = await db.scalar(
            select(Creative.study_id).where(Creative.id == UUID(published["creative_id"]))
        )
        snapshot = await db.scalar(select(StudySnapshot).where(StudySnapshot.study_id == study))
        assert snapshot is not None
        facts = {**snapshot.facts, "required_disclosures": [], "required_disclosure_records": []}
        await db.execute(
            update(StudySnapshot).where(StudySnapshot.id == snapshot.id).values(facts=facts)
        )

    await scene.owner(change)


async def _new_rules(scene: Scene, published: dict[str, Any]) -> None:
    async def change(db: AsyncSession) -> None:
        await db.execute(update(PolicyBundle).values(version=PolicyBundle.version + 1))

    await scene.owner(change)


async def _expire_consent(scene: Scene, published: dict[str, Any]) -> None:
    async def change(db: AsyncSession) -> None:
        await db.execute(
            update(MediaUpload).values(
                authorization_expires_at=datetime.now(UTC) - timedelta(minutes=1)
            )
        )

    await scene.owner(change)


async def _disconnect(scene: Scene, published: dict[str, Any]) -> None:
    async def change(db: AsyncSession) -> None:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == UUID(published["channel_account_id"]))
            .values(state=AccountState.DISCONNECTED, token_encrypted=None)
        )

    await scene.owner(change)


async def _stale_approval(scene: Scene, published: dict[str, Any]) -> None:
    scene.guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["POLICY_CHANGED"]})


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_edit, "CREATIVE_EDITED"),
        (_close_study, "STUDY_CLOSED"),
        (_draft_study, "STUDY_NOT_READY"),
        (_new_rules, "VALIDATION_NOT_CURRENT"),
        (_expire_consent, "MEDIA_AUTHORIZATION_EXPIRED"),
        (_disconnect, "ACCOUNT_NOT_PUBLISHABLE"),
        (_stale_approval, "APPROVAL_NOT_FRESH"),
    ],
)
async def test_a_change_between_approval_and_dispatch_blocks_unsent_content(
    scene: Scene, change: Change, code: str
) -> None:
    asset = await scene.add_upload()
    published = await scene.publish(content_type="image", asset_id=asset)
    await change(scene, published)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == code
    assert body["attempts"][0]["state"] == "BLOCKED"
    assert scene.meta.calls == []


async def test_without_an_approval_guard_dispatch_fails_closed(scene: Scene) -> None:
    published = await scene.publish()

    await scene.run(publishing=scene.publishing(guard=None))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_GUARD_UNAVAILABLE"
    assert scene.meta.calls == []


async def test_publishing_switched_off_blocks_instead_of_sending(scene: Scene) -> None:
    published = await scene.publish()

    await scene.run(publishing=scene.publishing(publisher=None))

    assert (await _read(scene, published["publication_id"]))["state_code"] == "PUBLISHING_DISABLED"


async def test_the_tenant_pause_holds_dispatch_until_resumed(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    paused = await scene.client.post(
        "/v1/marketing/publishing-controls/pause",
        headers=scene.headers(),
        json={"reason": "Incident review"},
    )
    assert paused.status_code == 200

    await scene.run()
    waiting = await _read(scene, published["publication_id"])
    await scene.client.post("/v1/marketing/publishing-controls/resume", headers=scene.headers())
    await _due_now(connection, world)
    await scene.run()

    assert waiting["state"] == "QUEUED"
    assert waiting["state_code"] == "PUBLISHING_PAUSED"
    assert (await _read(scene, published["publication_id"]))["state"] == "PUBLISHED"
    assert scene.meta.sends() == 1


async def test_the_global_pause_holds_every_tenant(scene: Scene) -> None:
    published = await scene.publish()
    paused = get_settings().model_copy(update={"publishing_paused": True})

    await scene.run(settings=paused)

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "QUEUED"
    assert body["state_code"] == "PUBLISHING_PAUSED"
    assert scene.meta.calls == []


async def test_after_a_restore_or_long_pause_a_missed_post_is_blocked_not_sent_late(
    scene: Scene,
) -> None:
    published = await scene.publish()
    due = datetime.fromisoformat(published["dispatch_at"])

    await scene.run(now=due + timedelta(hours=2))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "SCHEDULE_MISSED"
    assert scene.meta.calls == []


async def test_a_throttled_page_backs_off_without_holding_up_other_pages(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    assert scene.social is not None
    throttled = await scene.publish()
    other = await scene.publish(account=scene.social.a_fb2)
    scene.meta.errors["publish_text"] = [
        MetaPublishError(FailureKind.THROTTLED, "Page request limit reached", code=32)
    ]

    await scene.run()

    first = await _read(scene, throttled["publication_id"])
    assert first["state"] == "QUEUED"
    assert first["state_code"] == "PROVIDER_RETRY"
    assert (await _read(scene, other["publication_id"]))["state"] == "PUBLISHED"
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(text("SET LOCAL ROLE marketing_worker"))
    backoff = (await connection.execute(select(PublicationAccountBackoff))).one()
    await connection.execute(text("SET LOCAL ROLE marketing_app"))
    assert backoff.channel_account_id == UUID(throttled["channel_account_id"])
    assert backoff.consecutive_failures == 1
    # While the account backs off, its post waits even when its event is due.
    await _due_now(connection, world)
    await scene.run()
    assert (await _read(scene, throttled["publication_id"]))["state_code"] == "ACCOUNT_BACKOFF"
    assert scene.meta.sends() == 2


@pytest.mark.parametrize(
    ("kind", "state", "code"),
    [
        (FailureKind.TOKEN_INVALID, "BLOCKED", "ACCOUNT_TOKEN_INVALID"),
        (FailureKind.PERMISSION, "BLOCKED", "ACCOUNT_PERMISSION_MISSING"),
        (FailureKind.REJECTED, "FAILED", "PROVIDER_REJECTED"),
    ],
)
async def test_a_refusal_ends_the_attempt_without_publishing(
    scene: Scene, kind: FailureKind, state: str, code: str
) -> None:
    published = await scene.publish()
    scene.meta.errors["publish_text"] = [MetaPublishError(kind, "Refused by Meta", code=100)]

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == state
    assert body["state_code"] == code
    assert body["permalink_url"] is None


async def test_retries_before_acceptance_are_bounded(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await scene.publish()
    settings = get_settings().model_copy(
        update={"publication_max_submit_tries": 2, "publication_account_backoff_base_seconds": 1}
    )
    scene.meta.errors["publish_text"] = [
        MetaPublishError(FailureKind.RETRYABLE, "Meta could not be reached.") for _ in range(2)
    ]

    await scene.run(settings=settings)
    await _due_now(connection, world)
    later = datetime.now(UTC) + timedelta(seconds=5)
    await scene.run(settings=settings, now=later)

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_RETRIES_EXHAUSTED"


async def test_the_daily_cap_per_account_holds_further_posts(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    settings = get_settings().model_copy(update={"publication_max_per_account_per_day": 1})
    first = await scene.publish()
    await scene.run(settings=settings)
    second = await scene.publish()

    await scene.run(settings=settings)

    assert (await _read(scene, first["publication_id"]))["state"] == "PUBLISHED"
    body = await _read(scene, second["publication_id"])
    assert body["state"] == "QUEUED"
    assert body["state_code"] == "ACCOUNT_DAILY_LIMIT"


async def test_cancel_is_refused_once_the_post_may_be_live(scene: Scene) -> None:
    published = await scene.publish()
    await scene.run()
    body = await _read(scene, published["publication_id"])

    response = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/cancel",
        headers=scene.headers(**{"If-Match": f'"{body["version"]}"'}),
    )

    assert response.status_code == 409
    assert response.json()["details"]["state"] == "PUBLISHED"
    assert "remove it on the Facebook Page" in response.json()["details"]["residual_risk"]


def _live_settings(**changes: object) -> Settings:
    values: dict[str, object] = {
        "publishing_mode": "live",
        "meta_app_secret": SecretStr("app-secret"),
        "token_encryption_key": SecretStr("k1:" + "A" * 43 + "="),
        "aws_s3_bucket": "synthetic-test",
        **changes,
    }
    return get_settings().model_copy(update=values)


async def test_live_publishing_starts_with_nrc12s_guard_wired() -> None:
    settings = _live_settings()

    check_publishing_settings(settings)
    async with httpx.AsyncClient() as http:
        live = build_publishing(settings, http)

    assert APPROVAL_GUARD_WIRED
    assert live.guard is assert_dispatch_allowed
    assert isinstance(live.publisher, HttpMetaPublisher)
    assert not live.publisher.simulated


async def test_live_publishing_is_refused_without_a_guard_or_its_secrets() -> None:
    with pytest.raises(WorkerConfigError, match=r"approval guard \(NRC-12\) is not wired"):
        check_live_publishing(_live_settings(), None)
    with pytest.raises(WorkerConfigError, match="missing TOKEN_ENCRYPTION_KEY"):
        check_publishing_settings(_live_settings(token_encryption_key=None))


async def test_live_publishing_refuses_a_send_timeout_longer_than_the_lease() -> None:
    # A send that outlives its lease could be leased again by another worker mid-call.
    with pytest.raises(WorkerConfigError, match="PUBLICATION_SUBMIT_TIMEOUT_SECONDS"):
        check_publishing_settings(
            _live_settings(worker_lease_seconds=60, publication_submit_timeout_seconds=60)
        )
    check_publishing_settings(
        _live_settings(worker_lease_seconds=60, publication_submit_timeout_seconds=45)
    )


async def test_the_live_worker_gives_meta_the_send_timeout() -> None:
    seen: list[httpx.Request] = []

    def meta(request: httpx.Request) -> httpx.Response:
        # Fake Graph API, /photos answer shape from Meta's Page Photos reference.
        seen.append(request)
        return httpx.Response(200, json={"id": "777", "post_id": "1001_778"})

    settings = _live_settings(publication_submit_timeout_seconds=40)
    async with httpx.AsyncClient(transport=httpx.MockTransport(meta), timeout=5) as http:
        live = build_publishing(settings, http)
        assert live.publisher is not None
        await live.publisher.publish_photo(
            "1001", SecretStr("page-token"), "https://media.example.test/a.png", None
        )

    assert seen[0].extensions["timeout"]["read"] == 40


async def test_the_simulator_is_labelled_and_off_publishes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient() as http:
        off = build_publishing(get_settings(), http)
        simulated = build_publishing(
            get_settings().model_copy(update={"publishing_mode": "simulator"}), http
        )

    assert off.publisher is None
    assert off.instagram is None
    assert off.guard is simulated.guard is assert_dispatch_allowed
    assert simulated.publisher is not None
    assert simulated.publisher.simulated
    assert simulated.instagram is not None
    assert simulated.instagram.simulated
    assert "PUBLISHING_MODE=simulator (demo fallback)" in caplog.text
    assert "nothing reaches Facebook or Instagram" in caplog.text


async def test_worker_role_cannot_see_another_tenants_publications(
    scene: Scene, sessions: Sessions, world: World
) -> None:
    published = await scene.publish()

    async with sessions() as db:
        await bind_tenant(db, world.b.tenant_id)
        rows = await db.execute(text("SELECT id FROM publications"))
        seen = rows.all()

    assert seen == []
    assert published["state"] == "QUEUED"
