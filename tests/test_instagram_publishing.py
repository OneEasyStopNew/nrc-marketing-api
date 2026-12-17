# Instagram publishing (NRC-15) on NRC-14's scheduler, records, attempts and reconciliation.
# Instagram is a SIMULATED fake with scripted failures (tests/publication_world.FakeInstagram),
# NRC-12's guard is faked; nothing calls the Graph API. Real-account evidence is pending.

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.models import ChannelAccount, CreativeVersion, MediaUpload, PublicationAccountBackoff
from app.models.channel_accounts import AccountState
from app.models.enums import FORMAT_SPECS, Channel, MediaKind, PostFormat, format_spec
from app.schemas.channel_capabilities import ContentType, Network
from app.services.channel_capabilities import RECORDS, format_rule
from app.services.providers.instagram_publisher import (
    ContainerKind,
    ContainerPhase,
    ContainerStatus,
)
from app.services.providers.meta_publisher import (
    FailureKind,
    MetaOutcomeUnknownError,
    MetaPublishError,
)
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.publication_checks import PublicationBlockedError, check_caption
from tests.conftest import AuthHeaders, Sessions, World, bind_test_tenant
from tests.publication_world import (
    CAPTION,
    PUBLICATIONS,
    FakeGuard,
    FakeMedia,
    FakeMeta,
    Scene,
    due_now,
    expire_leases,
)
from tests.social_world import Api

API = "/v1/marketing"
EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples"
BOTH = ["facebook", "instagram"]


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


async def _photo(scene: Scene, creative: UUID, **changes: Any) -> UUID:
    # The Instagram copy (a 4:5 JPEG) of an upload whose release covers Facebook and Instagram,
    # attached to the creative's version 1.
    values: dict[str, Any] = {"mime_type": "image/jpeg", "channels": BOTH, **changes}
    return await scene.add_instagram_copy(creative, **values)


async def _reel(scene: Scene) -> UUID:
    return await scene.add_upload(mime_type="video/mp4", channels=BOTH)


async def _ig_post(scene: Scene, *, content_type: str = "image", **changes: Any) -> dict[str, Any]:
    creative = await scene.creative(post_format="feed_image")
    asset = await (
        _reel(scene) if content_type == "short_video" else _photo(scene, creative, **changes)
    )
    published = await scene.publish(
        content_type=content_type, asset_id=asset, account=scene.ig_account, creative_id=creative
    )
    # Due by the database clock too (the API stamps dispatch_at with the app clock).
    await due_now(scene.connection, scene.world)
    return published


# AC1: approved image and Reel publishes return confirmed ids and permalinks.


async def test_an_instagram_image_is_published_with_the_media_id_and_metas_permalink(
    scene: Scene,
) -> None:
    published = await _ig_post(scene)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    attempt = body["attempts"][0]
    assert body["channel"] == "instagram"
    assert body["state"] == "PUBLISHED"
    assert body["provider_post_id"] == next(iter(scene.instagram.media))
    assert body["permalink_url"].startswith("https://simulated-instagram.invalid/p/")
    assert "remove it in the Instagram account" in body["residual_risk"]
    assert attempt["provider_container_id"] is not None
    assert attempt["publish_requested_at"] is not None
    assert attempt["outcome_source"] == "submit"
    assert scene.instagram.calls == [
        "create_container",
        "container_status",
        "publishing_quota",
        "publish_container",
        "media_status",
    ]
    assert scene.instagram.seen_kinds == [ContainerKind.IMAGE]
    assert scene.instagram.seen_captions == [CAPTION]
    assert scene.instagram.seen_urls[0].startswith("https://media.example.test/generated-images/")
    assert scene.meta.calls == []


async def test_an_instagram_feed_video_is_published_as_a_reel_shared_to_the_feed(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    # Approved as feed_video and posted as content type video (4:5 here); Instagram has no other
    # video type for a feed post, so it goes out as the Reel container the Reel uses.
    asset = await scene.add_upload(mime_type="video/mp4", channels=BOTH, width=1080, height=1350)
    creative = await scene.creative(post_format="feed_image")
    approval = await scene.approve(creative, 1, asset)
    scene.guard.allow(approval, creative, 1, asset, post_format=PostFormat.FEED_VIDEO)
    response = await scene.post(
        scene.body(
            creative, approval, content_type="video", asset_id=asset, account=scene.ig_account
        )
    )
    assert response.status_code == 202, response.text
    publication_id = response.json()["publication_id"]
    await due_now(connection, world)

    for _ in range(2):
        await scene.run()
        await due_now(connection, world)
    done = await _read(scene, publication_id)

    assert response.json()["content_type"] == "video"
    assert done["state"] == "PUBLISHED"
    assert scene.instagram.seen_kinds == [ContainerKind.REELS]
    assert scene.instagram.seen_captions == [CAPTION]
    assert scene.instagram.sends() == 1
    assert scene.meta.calls == []


async def test_an_instagram_reel_is_submitting_while_its_container_processes_then_published(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene, content_type="short_video")

    await scene.run()
    processing = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    done = await _read(scene, published["publication_id"])

    # AC2: a container still in progress is never shown as a publication.
    assert processing["state"] == "SUBMITTING"
    assert processing["state_code"] == "INSTAGRAM_CONTAINER_IN_PROGRESS"
    assert processing["permalink_url"] is None
    assert processing["published_at"] is None
    assert processing["attempts"][0]["provider_container_id"] is not None
    assert processing["attempts"][0]["publish_requested_at"] is None
    assert done["state"] == "PUBLISHED"
    assert done["permalink_url"] is not None
    assert scene.instagram.seen_kinds == [ContainerKind.REELS]
    assert scene.instagram.calls.count("create_container") == 1
    assert scene.instagram.sends() == 1


# AC2: a FINISHED container is not a publication.


async def test_a_finished_container_waits_when_instagrams_quota_is_used_up(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    scene.instagram.quota_total = 0
    published = await _ig_post(scene)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "QUEUED"
    assert body["state_code"] == "PROVIDER_DAILY_LIMIT"
    assert body["permalink_url"] is None
    attempt = body["attempts"][0]
    assert attempt["provider_container_id"] is not None
    assert attempt["publish_requested_at"] is None
    assert scene.instagram.sends() == 0
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(text("SET LOCAL ROLE marketing_worker"))
    backoff = (await connection.execute(select(PublicationAccountBackoff))).one()
    await connection.execute(text("SET LOCAL ROLE marketing_app"))
    assert backoff.channel_account_id == scene.ig_account
    assert backoff.last_error_code == "PROVIDER_DAILY_LIMIT"
    assert backoff.blocked_until > datetime.now(UTC)


async def test_instagrams_limit_refusal_at_publish_is_a_wait_not_a_failure(scene: Scene) -> None:
    published = await _ig_post(scene)
    scene.instagram.errors["publish_container"] = [
        MetaPublishError(FailureKind.THROTTLED, "Daily limit reached.", code=9, subcode=2207042)
    ]

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "QUEUED"
    assert body["state_code"] == "PROVIDER_DAILY_LIMIT"
    # Certainly refused: the publish mark is lifted, the container is kept for later.
    assert body["attempts"][0]["publish_requested_at"] is None
    assert body["attempts"][0]["provider_container_id"] is not None
    assert scene.instagram.published() == 0


# AC3: a restart between container creation and publish resumes with the same record.


async def test_a_restart_after_the_container_resumes_with_it_and_publishes_once(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene)
    scene.instagram.errors["container_status"] = [RuntimeError("worker killed mid-poll")]

    await scene.run()
    crashed = await scene.attempts(published["publication_id"])
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert crashed[0].provider_container_id is not None
    assert crashed[0].publish_requested_at is None
    assert body["state"] == "PUBLISHED"
    assert len(body["attempts"]) == 1
    assert body["attempts"][0]["provider_container_id"] == crashed[0].provider_container_id
    assert scene.instagram.calls.count("create_container") == 1
    assert scene.instagram.sends() == 1
    # The approval guard ran again before the resumed publish (its full checks, then the
    # recheck right before the publish mark).
    assert scene.guard.calls == [UUID(published["approval_id"])] * 4


# Review: the approval is checked again after the container and quota calls, on a fresh clock,
# right before the publish mark. Expiry while the container processes is the realistic case.


def _late_clock(hours: int) -> Callable[[], datetime]:
    return lambda: datetime.now(UTC) + timedelta(hours=hours)


async def test_an_approval_expiring_while_the_container_processes_blocks_before_the_mark(
    scene: Scene,
) -> None:
    published = await _ig_post(scene)
    expires_at = datetime.now(UTC) + timedelta(hours=1)
    scene.guard.expires_at = expires_at

    await scene.run(publishing=scene.publishing(clock=_late_clock(2)))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["permalink_url"] is None
    attempt = body["attempts"][0]
    assert attempt["state"] == "BLOCKED"
    assert attempt["provider_container_id"] is not None
    assert attempt["publish_requested_at"] is None
    # The first dispatch check passed; the recheck after the quota call refused.
    assert scene.instagram.calls == ["create_container", "container_status", "publishing_quota"]
    assert scene.instagram.sends() == 0
    assert scene.guard.calls == [UUID(published["approval_id"])] * 3
    recheck_at = scene.guard.seen_now[-1]
    assert recheck_at is not None
    assert recheck_at >= expires_at


async def test_a_reel_whose_approval_expires_during_processing_is_never_published(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene, content_type="short_video")
    scene.guard.expires_at = datetime.now(UTC) + timedelta(hours=1)
    late = scene.publishing(clock=_late_clock(2))

    await scene.run(publishing=late)
    processing = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run(publishing=late)

    body = await _read(scene, published["publication_id"])
    assert processing["state"] == "SUBMITTING"
    assert processing["state_code"] == "INSTAGRAM_CONTAINER_IN_PROGRESS"
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["attempts"][0]["publish_requested_at"] is None
    assert "publish_container" not in scene.instagram.calls
    assert scene.instagram.sends() == 0


async def test_an_approval_still_fresh_at_the_recheck_publishes(scene: Scene) -> None:
    published = await _ig_post(scene)
    scene.guard.expires_at = datetime.now(UTC) + timedelta(hours=3)

    await scene.run(publishing=scene.publishing(clock=_late_clock(2)))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["publish_requested_at"] is not None
    assert scene.instagram.sends() == 1
    assert scene.guard.calls == [UUID(published["approval_id"])] * 3


async def test_every_approval_check_of_an_instagram_post_is_for_the_instagram_account(
    scene: Scene,
) -> None:
    # NRC-12's guard is asked about the Instagram placement at scheduling, at dispatch and right
    # before the publish mark, the same three checks a Facebook Reel gets.
    published = await _ig_post(scene)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert scene.guard.calls == [UUID(published["approval_id"])] * 3
    assert {(p.channel, p.channel_account_id) for p in scene.guard.placements} == {
        (Channel.INSTAGRAM, scene.ig_account)
    }


async def test_an_instagram_account_moved_out_of_the_set_after_scheduling_is_blocked_by_the_gate(
    scene: Scene,
) -> None:
    # NRC-31's dispatch gate runs for Instagram as for Facebook: the post was scheduled for the
    # Brand North set, so moving the account to another set blocks it before any container.
    published = await _ig_post(scene)
    api = Api(scene.client, scene.auth, scene.tenant)
    other, _ = await api.team("Brand East", [], ["publisher-a"], "publish")
    assert (await api.put_account(other, scene.ig_account)).status_code == 200

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "ACCOUNT_NOT_IN_SET")
    assert body["attempts"][0]["provider_container_id"] is None
    assert scene.instagram.calls == []


async def test_a_change_during_the_restart_still_blocks_the_recorded_container(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene)
    scene.instagram.errors["container_status"] = [RuntimeError("worker killed mid-poll")]
    await scene.run()

    async def expire(db: AsyncSession) -> None:
        await db.execute(
            update(MediaUpload).values(
                authorization_expires_at=datetime.now(UTC) - timedelta(minutes=1)
            )
        )

    await scene.owner(expire)
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "MEDIA_AUTHORIZATION_EXPIRED"
    assert scene.instagram.sends() == 0


async def test_a_restart_after_publish_was_requested_is_looked_up_never_resent(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene)
    scene.instagram.lose_answer.add("publish_container")
    scene.instagram.errors["publish_container"] = [RuntimeError("worker killed mid-publish")]

    await scene.run()
    crashed = await scene.load(published["publication_id"])
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert crashed.state.value == "SUBMITTING"
    assert unknown["state"] == "UNKNOWN"
    assert unknown["state_code"] == "SUBMIT_INTERRUPTED"
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "lookup"
    assert scene.instagram.sends() == 1
    assert scene.instagram.published() == 1


async def test_an_expired_container_is_replaced_before_anything_is_published(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene)
    scene.instagram.status_override = ContainerStatus(ContainerPhase.EXPIRED, None, "simulated")

    await scene.run()
    first = (await scene.attempts(published["publication_id"]))[0].provider_container_id
    scene.instagram.status_override = None
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert first is None
    assert body["state"] == "PUBLISHED"
    assert scene.instagram.calls.count("create_container") == 2
    assert scene.instagram.sends() == 1


# AC4: unsupported media, caption limits, expired authorizations and permissions block clearly.


async def test_instagram_media_and_caption_limits_are_refused_with_a_reason(
    scene: Scene,
) -> None:
    # Copies too large or out of shape can only be old or hand-made rows (the attach makes them
    # fit); an upload as uploaded is never sent to Instagram.
    cases: dict[str, tuple[UUID, UUID]] = {}
    shapes: dict[str, dict[str, Any]] = {
        "too large": {"size_bytes": 8 * 1024 * 1024 + 1},
        "too tall": {"width": 1080, "height": 1920},
        "too wide": {"width": 1920, "height": 1000},
        "facebook-only release": {"channels": ["facebook"]},
        "expired release": {"expires_at": datetime.now(UTC) - timedelta(days=1)},
    }
    for name, changes in shapes.items():
        creative = await scene.creative(post_format="feed_image")
        cases[name] = (creative, await _photo(scene, creative, **changes))
    for name, mime_type in (("uploaded png", "image/png"), ("uploaded jpeg", "image/jpeg")):
        upload = await scene.add_upload(mime_type=mime_type, channels=BOTH, height=1350)
        cases[name] = (await scene.creative(post_format="feed_image"), upload)
    reasons: dict[str, str] = {}
    for name, (creative, asset) in cases.items():
        response = await scene.post(
            scene.body(
                creative,
                await scene.approve(creative, 1, asset),
                content_type="image",
                asset_id=asset,
                account=scene.ig_account,
            )
        )
        assert response.status_code == 409, response.text
        reasons[name] = response.json()["details"]["reason"]
    hashtags = " ".join(f"#study{i}" for i in range(31))
    mentions = " ".join(f"@clinic.{i}" for i in range(21))
    for name, caption in (("hashtags", hashtags), ("mentions", mentions)):
        creative = await scene.creative(
            caption=f"Join the study. {caption}", post_format="feed_image"
        )
        asset = await _photo(scene, creative)
        response = await scene.post(
            scene.body(
                creative,
                await scene.approve(creative, 1, asset),
                content_type="image",
                asset_id=asset,
                account=scene.ig_account,
            )
        )
        reasons[name] = response.json()["details"]["reason"]
        assert response.json()["details"]["max"] == (30 if name == "hashtags" else 20)

    assert reasons == {
        "uploaded png": "MEDIA_NOT_INSTAGRAM_READY",
        "uploaded jpeg": "MEDIA_NOT_INSTAGRAM_READY",
        "too large": "MEDIA_TOO_LARGE",
        "too tall": "MEDIA_ASPECT_RATIO",
        "too wide": "MEDIA_ASPECT_RATIO",
        "facebook-only release": "MEDIA_NOT_AUTHORIZED",
        "expired release": "MEDIA_AUTHORIZATION_EXPIRED",
        "hashtags": "CAPTION_TOO_MANY_HASHTAGS",
        "mentions": "CAPTION_TOO_MANY_MENTIONS",
    }
    assert scene.instagram.calls == []


async def test_the_same_media_and_caption_still_go_to_facebook(scene: Scene) -> None:
    # Instagram's limits are Instagram's: a 9:16 PNG with 31 hashtags is fine on a Page.
    asset = await scene.add_upload(mime_type="image/png", channels=BOTH)
    hashtags = " ".join(f"#study{i}" for i in range(31))
    creative = await scene.creative(caption=f"Join the study. {hashtags}", post_format="feed_image")

    published = await scene.publish(content_type="image", asset_id=asset, creative_id=creative)

    assert published["state"] == "QUEUED"


async def test_an_upload_still_goes_to_facebook_as_it_was_uploaded(scene: Scene) -> None:
    # NRC-15 changes nothing for a Page: the upload's own object is sent, no copy is made.
    asset = await scene.add_upload(mime_type="image/png", channels=BOTH)
    published = await scene.publish(content_type="image", asset_id=asset)
    await due_now(scene.connection, scene.world)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert (body["channel"], body["state"]) == ("facebook", "PUBLISHED")
    assert scene.media.signed == [f"uploads/2026/12/{asset}.png"]
    assert scene.meta.calls[0] == "publish_photo"
    assert scene.instagram.calls == []


@pytest.mark.parametrize(
    ("caption", "reason"),
    [
        ("a" * 2200, None),
        ("a" * 2201, "CAPTION_TOO_LONG"),
        (" ".join(f"#t{i}" for i in range(30)), None),
        (" ".join(f"#t{i}" for i in range(31)), "CAPTION_TOO_MANY_HASHTAGS"),
        (" ".join(f"#estudio{i}ñ" for i in range(31)), "CAPTION_TOO_MANY_HASHTAGS"),
        (" ".join(f"@user_{i}" for i in range(20)), None),
        (" ".join(f"@user_{i}" for i in range(21)), "CAPTION_TOO_MANY_MENTIONS"),
        # E-mail addresses and in-word marks are not mentions or hashtags.
        (" ".join(f"desk{i}@clinic.example" for i in range(25)), None),
        (" ".join(f"room#{i}" for i in range(40)), None),
        (None, None),
    ],
)
def test_instagram_caption_limits(caption: str | None, reason: str | None) -> None:
    if reason is None:
        check_caption(Network.INSTAGRAM, caption)
        check_caption(Network.FACEBOOK, caption)
        return
    with pytest.raises(PublicationBlockedError) as caught:
        check_caption(Network.INSTAGRAM, caption)
    assert caught.value.reason == reason
    check_caption(Network.FACEBOOK, caption)


async def test_a_caption_edited_past_the_limit_in_the_database_blocks_dispatch(
    scene: Scene,
) -> None:
    published = await _ig_post(scene)

    async def overlong(db: AsyncSession) -> None:
        await db.execute(
            update(CreativeVersion)
            .where(CreativeVersion.creative_id == UUID(published["creative_id"]))
            .values(caption="a" * 2201)
        )

    await scene.owner(overlong)
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "CAPTION_TOO_LONG"
    assert scene.instagram.calls == []


async def test_missing_instagram_permissions_block_at_scheduling_and_at_dispatch(
    scene: Scene,
) -> None:
    # Meta refuses a permission while publishing: BLOCKED with the reason, nothing published.
    first = await _ig_post(scene)
    scene.instagram.errors["create_container"] = [
        MetaPublishError(FailureKind.PERMISSION, "Permissions error", code=10)
    ]
    await scene.run()
    refused = await _read(scene, first["publication_id"])

    async def missing(db: AsyncSession) -> None:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == scene.ig_account)
            .values(
                state=AccountState.PERMISSION_MISSING,
                missing_permissions=["instagram_content_publish"],
            )
        )

    await scene.owner(missing)
    creative = await scene.creative(post_format="feed_image")
    asset = await _photo(scene, creative)
    scheduled = await scene.post(
        scene.body(
            creative,
            await scene.approve(creative, 1, asset),
            content_type="image",
            asset_id=asset,
            account=scene.ig_account,
        )
    )

    assert refused["state"] == "BLOCKED"
    assert refused["state_code"] == "ACCOUNT_PERMISSION_MISSING"
    assert scheduled.status_code == 409
    assert scheduled.json()["details"]["reason"] == "ACCOUNT_NOT_PUBLISHABLE"
    assert scheduled.json()["details"]["availability"] == "scope_missing"
    assert scene.instagram.sends() == 0


async def test_instagram_rejecting_the_video_fails_with_its_reason_and_publishes_nothing(
    scene: Scene,
) -> None:
    published = await _ig_post(scene, content_type="short_video")
    scene.instagram.status_override = ContainerStatus(ContainerPhase.ERROR, 2207026, "simulated")

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_PROCESSING_FAILED"
    assert "MP4 or MOV" in body["state_message"]
    assert body["permalink_url"] is None
    assert scene.instagram.sends() == 0


async def test_a_refused_caption_at_instagram_fails_with_the_subcode(scene: Scene) -> None:
    published = await _ig_post(scene)
    scene.instagram.errors["create_container"] = [
        MetaPublishError(
            FailureKind.REJECTED,
            "The caption is over Instagram's limits (2,200 characters, 30 hashtags, 20 @mentions).",
            code=36004,
            subcode=2207010,
        )
    ]

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_REJECTED"
    assert '"meta_subcode": 2207010' in body["state_message"]


# AC5: partial multi-channel success never republishes the successful Facebook post.


async def test_a_failed_instagram_attempt_never_touches_the_facebook_post_of_the_same_version(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative(post_format="feed_image")
    asset = await _photo(scene, creative)
    approval = await scene.approve(creative, 1, asset)
    facebook = await scene.post(
        scene.body(creative, approval, content_type="image", asset_id=asset)
    )
    instagram = await scene.post(
        scene.body(
            creative, approval, content_type="image", asset_id=asset, account=scene.ig_account
        )
    )
    assert facebook.status_code == instagram.status_code == 202
    fb_id, ig_id = facebook.json()["publication_id"], instagram.json()["publication_id"]
    scene.instagram.status_override = ContainerStatus(ContainerPhase.ERROR, 2207032, "simulated")
    # Both events due by the database clock (the API stamps them with the app clock).
    await due_now(connection, world)

    await scene.run()
    fb_before = await _read(scene, fb_id)
    ig_failed = await _read(scene, ig_id)
    scene.instagram.status_override = None
    retried = await scene.client.post(
        f"{PUBLICATIONS}/{ig_id}/retry",
        headers=scene.headers(**{"If-Match": f'"{ig_failed["version"]}"'}),
    )
    await due_now(connection, world)
    await scene.run()
    fb_after = await _read(scene, fb_id)
    ig_done = await _read(scene, ig_id)
    listed = await scene.client.get(
        PUBLICATIONS, headers=scene.headers(), params={"creative_id": str(creative)}
    )

    assert fb_before["state"] == "PUBLISHED"
    assert ig_failed["state"] == "FAILED"
    assert retried.status_code == 202, retried.text
    assert ig_done["state"] == "PUBLISHED"
    assert [a["number"] for a in ig_done["attempts"]] == [2, 1]
    # The Facebook publication is exactly as it was: same version, one attempt, one post.
    assert fb_after == fb_before
    assert len(fb_after["attempts"]) == 1
    assert scene.meta.sends() == 1
    assert scene.instagram.sends() == 1
    assert {(p["channel"], p["state"]) for p in listed.json()["items"]} == {
        ("facebook", "PUBLISHED"),
        ("instagram", "PUBLISHED"),
    }


async def test_one_publication_per_account_even_across_channels(scene: Scene) -> None:
    creative = await scene.creative(post_format="feed_image")
    asset = await _photo(scene, creative)
    approval = await scene.approve(creative, 1, asset)
    body = scene.body(
        creative, approval, content_type="image", asset_id=asset, account=scene.ig_account
    )

    first = await scene.post(body)
    again = await scene.post(body)

    assert first.status_code == 202
    assert again.status_code == 409
    assert again.json()["code"] == "PUBLICATION_EXISTS"


# AC6: an unknown publish outcome is reconciled, never published twice.


async def test_a_lost_publish_answer_is_reconciled_by_the_container_not_resent(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _ig_post(scene)
    scene.instagram.lose_answer.add("publish_container")
    scene.instagram.errors["publish_container"] = [
        MetaOutcomeUnknownError("No answer from Meta (ReadTimeout).")
    ]

    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    retry = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{unknown["version"]}"'}),
    )
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert unknown["state"] == "UNKNOWN"
    assert unknown["state_code"] == "PROVIDER_OUTCOME_UNKNOWN"
    assert unknown["permalink_url"] is None
    assert retry.status_code == 409
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "lookup"
    # Confirmed by the container; the media id never came back, so there is no permalink.
    assert body["permalink_url"] is None
    assert scene.instagram.sends() == 1


async def test_an_operator_can_give_the_ig_media_id_and_it_is_verified_with_instagram(
    scene: Scene,
) -> None:
    published = await _ig_post(scene)
    scene.instagram.lose_answer.add("publish_container")
    scene.instagram.errors["publish_container"] = [
        MetaOutcomeUnknownError("No answer from Meta (ReadTimeout).")
    ]
    await scene.run()
    found = next(iter(scene.instagram.media))

    confirmed = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={
            "resolution": "confirmed_published",
            "provider_post_id": found,
            "note": "Seen on the Instagram profile at 10:02 with the approved caption.",
        },
    )
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert confirmed.status_code == 202, confirmed.text
    assert body["state"] == "PUBLISHED"
    assert body["provider_post_id"] == found
    assert body["permalink_url"] == f"https://simulated-instagram.invalid/p/{found}"
    assert body["attempts"][0]["outcome_source"] == "operator"
    assert scene.instagram.sends() == 1


async def test_a_finished_container_after_a_lost_answer_stays_unknown_for_a_person(
    scene: Scene, connection: AsyncConnection, world: World, settings_box: list[Settings]
) -> None:
    published = await _ig_post(scene)
    # The answer is lost and Instagram did not publish: the container stays FINISHED.
    scene.instagram.errors["publish_container"] = [
        MetaOutcomeUnknownError("No answer from Meta (ReadTimeout).")
    ]
    await scene.run()
    await due_now(connection, world)
    await scene.run()
    looked_up = await _read(scene, published["publication_id"])
    late = datetime.now(UTC) + timedelta(hours=2)
    await due_now(connection, world)
    await scene.run(now=late)
    stopped = await _read(scene, published["publication_id"])

    resolved = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={
            "resolution": "confirmed_not_published",
            "note": "Checked the Instagram profile and grid: no post from this attempt.",
        },
    )
    retried = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{resolved.json()["version"]}"'}),
    )
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert looked_up["state"] == stopped["state"] == "UNKNOWN"
    assert looked_up["permalink_url"] is None
    assert resolved.json()["state"] == "FAILED"
    assert retried.status_code == 202, retried.text
    assert body["state"] == "PUBLISHED"
    first, second = body["attempts"][1], body["attempts"][0]
    assert first["provider_container_id"] != second["provider_container_id"]
    assert scene.instagram.sends() == 2
    assert scene.instagram.published() == 1


# AC7: capability differences are exposed to the frontend and pinned by contract fixtures.


async def test_instagram_capabilities_differ_from_facebook_and_are_exposed(scene: Scene) -> None:
    instagram = await scene.client.get(
        f"{API}/channel-accounts/{scene.ig_account}/capabilities", headers=scene.headers()
    )
    facebook = await scene.client.get(
        f"{API}/channel-accounts/{scene.account}/capabilities", headers=scene.headers()
    )

    ig, fb = instagram.json(), facebook.json()
    assert ig["publishable_content_types"] == [
        "image",
        "multi_image",
        "video",
        "short_video",
        "story",
    ]
    assert fb["publishable_content_types"] == [
        "text",
        "image",
        "multi_image",
        "video",
        "short_video",
        "story",
    ]
    assert ig["capability_version"] == "instagram-v26.0-2026-12-17"
    assert ig["record"]["text_max_chars"] == 2200
    image = next(r for r in ig["record"]["formats"] if r["content_type"] == "image")
    assert image["mime_types"] == ["image/jpeg"]
    assert (image["min_aspect_ratio"], image["max_aspect_ratio"]) == ("4:5", "1.91:1")
    assert "30 hashtags, 20 @mentions" in image["note"]
    assert "pages_read_engagement" in ig["record"]["scopes"]


def test_the_instagram_contract_example_is_the_registry_record() -> None:
    examples = json.loads((EXAMPLES / "instagram_publications.json").read_text(encoding="utf-8"))
    shown = examples["account_capabilities_instagram"]["body"]

    assert shown["record"] == RECORDS[Network.INSTAGRAM].model_dump(mode="json")
    assert shown["capability_version"] == RECORDS[Network.INSTAGRAM].version
    assert shown["publishable_content_types"] == [
        ContentType.IMAGE.value,
        ContentType.MULTI_IMAGE.value,
        ContentType.VIDEO.value,
        ContentType.SHORT_VIDEO.value,
        ContentType.STORY.value,
    ]


# Instagram post formats (creatives made for Instagram): what generation makes is what Instagram
# takes, and every pinned image model can make it.


def _ratio(value: str) -> Fraction:
    width, height = (Decimal(part) for part in value.split(":"))
    return Fraction(width) / Fraction(height)


def test_the_instagram_feed_format_is_inside_instagrams_image_limits() -> None:
    feed = FORMAT_SPECS[(Channel.INSTAGRAM, PostFormat.FEED_IMAGE)]
    rule = format_rule(RECORDS[Network.INSTAGRAM], ContentType.IMAGE)
    assert rule is not None
    assert rule.min_aspect_ratio is not None
    assert rule.max_aspect_ratio is not None

    assert rule.mime_types == ("image/jpeg",)
    assert feed.mime_type in rule.mime_types
    # IG User Media reference: 320 to 1440 px wide, 4:5 to 1.91:1.
    assert 320 <= feed.width_px <= 1440
    shape = Fraction(feed.width_px, feed.height_px)
    assert _ratio(rule.min_aspect_ratio) <= shape <= _ratio(rule.max_aspect_ratio)
    assert shape == _ratio(feed.aspect_ratio)


def test_the_instagram_story_format_is_a_9_16_jpeg() -> None:
    story = FORMAT_SPECS[(Channel.INSTAGRAM, PostFormat.STORY_IMAGE)]

    assert (story.mime_type, story.aspect_ratio, story.width_px, story.height_px) == (
        "image/jpeg",
        "9:16",
        1080,
        1920,
    )


def test_every_channel_offers_both_image_formats_with_a_matching_spec() -> None:
    # Text posts (NRC-14) have no image, so no image spec: see tests/test_text_posts.py.
    # Threads, LinkedIn and X offer no creative formats of their own.
    for channel in (Channel.FACEBOOK, Channel.INSTAGRAM):
        for post_format in (PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE):
            spec = format_spec(channel, post_format)
            assert spec is not None
            assert spec.channel is channel
            assert Fraction(spec.width_px, spec.height_px) == _ratio(spec.aspect_ratio)
    # Instagram posts carry no link; Facebook keeps its link fields on images. A Reel has no
    # link on either channel (tests/test_video_post_format.py).
    assert {spec.channel for spec in FORMAT_SPECS.values()} == {Channel.FACEBOOK, Channel.INSTAGRAM}
    images = [spec for spec in FORMAT_SPECS.values() if spec.media_kind is MediaKind.IMAGE]
    assert {spec.channel for spec in images if spec.refused_fields} == {Channel.INSTAGRAM}


def test_every_pinned_image_model_can_make_every_format() -> None:
    # Why the Instagram feed image is 1:1 and not 4:5: only Ideogram takes 4:5.
    ratios = {spec.aspect_ratio for spec in FORMAT_SPECS.values()}
    for model in PINNED_MODELS.values():
        assert ratios <= model.aspect_ratios
