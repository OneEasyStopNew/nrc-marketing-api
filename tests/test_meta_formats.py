# Instagram carousels and Stories, Facebook multi-photo posts and Page Stories (NRC-32), on the
# NRC-14 scheduler, records, attempts and reconciliation. Instagram and Facebook are SIMULATED
# fakes with scripted failures (tests/publication_world.py) and NRC-12's guard is faked; nothing
# calls the Graph API. Real-account evidence is pending.

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.models import Asset, MediaUpload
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
from app.services.publication_checks import PublicationBlockedError, check_carousel_framing
from app.workers.publications import Publishing
from tests.conftest import AuthHeaders, Sessions, World
from tests.publication_world import (
    CAPTION,
    OK,
    PUBLICATIONS,
    FakeGuard,
    FakeMedia,
    FakeMeta,
    Scene,
    due_now,
    expire_leases,
)

API = "/v1/marketing"
BOTH = ["facebook", "instagram"]
CAROUSEL_ITEMS = {ContainerKind.CAROUSEL_IMAGE, ContainerKind.CAROUSEL_VIDEO}
# A carousel's items share the first item's framing (Instagram crops to it): 4:5 like _photo.
FOUR_BY_FIVE = {"width": 1080, "height": 1350}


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
    # The Instagram copy (a 4:5 JPEG, NRC-15) of an upload whose release covers Facebook and
    # Instagram, attached to the creative's version 1: Instagram takes only images this service
    # encoded.
    values: dict[str, Any] = {
        "mime_type": "image/jpeg",
        "channels": BOTH,
        "width": 1080,
        "height": 1350,
        **changes,
    }
    return await scene.add_instagram_copy(creative, **values)


async def _video(scene: Scene, **changes: Any) -> UUID:
    # A 9:16 MP4 whose release covers Facebook and Instagram.
    return await scene.add_upload(**{"mime_type": "video/mp4", "channels": BOTH, **changes})


async def _creative_for(scene: Scene, content_type: str) -> UUID | None:
    # A Story needs a story_image approval (NRC-32); other posts use the world's feed creative.
    return await scene.creative(post_format="story_image") if content_type == "story" else None


async def _schedule(
    scene: Scene,
    content_type: str,
    *,
    account: UUID,
    asset_id: UUID | None = None,
    asset_ids: Sequence[UUID] | None = None,
    creative: UUID | None = None,
) -> dict[str, Any]:
    creative = creative or await _creative_for(scene, content_type)
    published = await scene.publish(
        content_type=content_type,
        asset_id=asset_id,
        asset_ids=asset_ids,
        account=account,
        creative_id=creative,
    )
    # Due by the database clock too (the API stamps dispatch_at with the app clock).
    await due_now(scene.connection, scene.world)
    return published


async def _refusal(
    scene: Scene,
    content_type: str,
    *,
    account: UUID,
    asset_id: UUID | None = None,
    asset_ids: Sequence[UUID] | None = None,
    approved: Sequence[UUID] | None = None,
    creative: UUID | None = None,
) -> httpx.Response:
    creative = (
        creative
        or await _creative_for(scene, content_type)
        or await scene.creative(post_format="feed_image")
    )
    approval = await scene.approve(
        creative, 1, asset_id, asset_ids=asset_ids if approved is None else approved
    )
    return await scene.post(
        scene.body(
            creative,
            approval,
            content_type=content_type,
            asset_id=asset_id,
            asset_ids=asset_ids,
            account=account,
        )
    )


def _key(asset: UUID) -> str:
    return f"uploads/2026/12/{asset}"


def _copy_key(asset: UUID) -> str:
    # Where an upload's Instagram copy is stored (NRC-15).
    return f"generated-images/2026/12/{asset}"


# Instagram carousels.


async def test_an_instagram_carousel_is_one_post_with_its_items_in_the_approved_order(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [
        await _photo(scene, creative),
        await _video(scene, **FOUR_BY_FIVE),
        await _photo(scene, creative),
    ]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )

    await scene.run()
    processing = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])
    listed = await scene.client.get(PUBLICATIONS, headers=scene.headers())

    # The video item was still processing: no carousel container yet, nothing visible.
    assert processing["state"] == "SUBMITTING"
    assert processing["state_code"] == "INSTAGRAM_CONTAINER_IN_PROGRESS"
    assert len(processing["attempts"][0]["provider_child_ids"]) == 3
    assert processing["attempts"][0]["provider_container_id"] is None
    assert processing["attempts"][0]["publish_requested_at"] is None
    assert body["state"] == "PUBLISHED"
    assert body["permalink_url"].startswith("https://simulated-instagram.invalid/p/")
    assert body["asset_ids"] == [str(item) for item in items]
    assert body["asset_id"] == str(items[0])
    attempt = body["attempts"][0]
    # Items in the approved order, each once; the carousel lists them in that order.
    assert scene.instagram.seen_kinds == [
        ContainerKind.CAROUSEL_IMAGE,
        ContainerKind.CAROUSEL_VIDEO,
        ContainerKind.CAROUSEL_IMAGE,
    ]
    # The images are their Instagram copies; the video is sent as uploaded.
    assert [url.split("?")[0].rsplit(".", 1)[0] for url in scene.instagram.seen_urls] == [
        f"https://media.example.test/{_copy_key(items[0])}",
        f"https://media.example.test/{_key(items[1])}",
        f"https://media.example.test/{_copy_key(items[2])}",
    ]
    assert scene.instagram.seen_children == [tuple(attempt["provider_child_ids"])]
    # Captions go on the carousel only.
    assert scene.instagram.seen_captions == [None, None, None, CAPTION]
    assert attempt["provider_container_id"] is not None
    assert scene.instagram.sends() == 1
    # A carousel is one post against Instagram's quota.
    assert sum(scene.instagram.published_today.values()) == 1
    shown = next(p for p in listed.json()["items"] if p["publication_id"] == body["publication_id"])
    assert shown["asset_ids"] == body["asset_ids"]


async def test_a_restart_between_carousel_items_resumes_with_the_recorded_items(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(3)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )
    scene.instagram.errors["create_container"] = [OK, RuntimeError("worker killed between items")]

    await scene.run()
    crashed = (await scene.attempts(published["publication_id"]))[0]
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert crashed.provider_child_ids is not None
    assert len(crashed.provider_child_ids) == 1
    assert crashed.publish_requested_at is None
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["provider_child_ids"][0] == crashed.provider_child_ids[0]
    # The recorded item was reused, not made again: exactly three item containers exist.
    made = [c for c in scene.instagram.containers.values() if c.kind in CAROUSEL_ITEMS]
    assert len(made) == 3
    assert scene.instagram.sends() == 1


async def test_a_carousel_item_in_error_fails_the_post_and_publishes_nothing(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [
        await _photo(scene, creative),
        await _video(scene, **FOUR_BY_FIVE),
        await _photo(scene, creative),
    ]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )
    await scene.run()
    children = (await scene.attempts(published["publication_id"]))[0].provider_child_ids or []
    scene.instagram.status_by_container[children[1]] = ContainerStatus(
        ContainerPhase.ERROR, 2207026, "simulated"
    )

    await due_now(connection, world)
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "INSTAGRAM_CAROUSEL_ITEM_FAILED"
    assert body["state_message"].startswith("Carousel item 2: Instagram does not accept this video")
    assert '"position": 1' in body["state_message"]
    assert "create_carousel" not in scene.instagram.calls
    assert scene.instagram.sends() == 0


async def test_a_refused_carousel_item_publishes_nothing(scene: Scene) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(3)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )
    scene.instagram.errors["create_container"] = [
        OK,
        MetaPublishError(
            FailureKind.REJECTED,
            "The image's width:height is outside Instagram's 4:5 to 1.91:1.",
            code=36003,
            subcode=2207009,
        ),
    ]

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "FAILED"
    assert body["state_code"] == "PROVIDER_REJECTED"
    assert "create_carousel" not in scene.instagram.calls
    assert scene.instagram.sends() == 0
    assert scene.instagram.published() == 0


async def test_a_lost_carousel_publish_answer_is_reconciled_by_the_carousel_not_resent(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative), await _photo(scene, creative)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )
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
    assert unknown["attempts"][0]["publish_requested_at"] is not None
    assert retry.status_code == 409
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "lookup"
    assert scene.instagram.sends() == 1
    assert scene.instagram.published() == 1


# Every item is checked, at scheduling and again before anything is sent.


async def test_each_carousel_item_is_checked_at_scheduling_with_its_position(
    scene: Scene,
) -> None:
    ig = scene.ig_account
    creative = await scene.creative(post_format="feed_image")
    # An upload as uploaded, not its Instagram copy (NRC-15 converts uploads for Instagram).
    as_uploaded = await scene.add_upload(
        mime_type="image/png", channels=BOTH, width=1080, height=1350
    )
    png = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[await _photo(scene, creative), as_uploaded],
        creative=creative,
    )
    tall = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[
            await _photo(scene, creative),
            await _video(scene),
            await _photo(scene, creative, height=1920),
        ],
        creative=creative,
    )
    facebook_only = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[
            await _photo(scene, creative, channels=["facebook"]),
            await _photo(scene, creative),
        ],
        creative=creative,
    )
    eleven = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[await _photo(scene, creative) for _ in range(11)],
        creative=creative,
    )

    assert (png.status_code, png.json()["details"]["reason"]) == (409, "MEDIA_NOT_INSTAGRAM_READY")
    assert png.json()["details"]["position"] == 1
    assert tall.json()["details"]["reason"] == "MEDIA_ASPECT_RATIO"
    assert tall.json()["details"]["position"] == 2
    assert facebook_only.json()["details"]["reason"] == "MEDIA_NOT_AUTHORIZED"
    assert facebook_only.json()["details"]["position"] == 0
    assert eleven.json()["details"] == {
        "reason": "MEDIA_ITEM_COUNT",
        "count": 11,
        "min_items": 2,
        "max_items": 10,
    }
    assert scene.instagram.calls == []


async def test_an_item_that_stops_passing_after_scheduling_blocks_the_whole_carousel(
    scene: Scene,
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(3)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )

    async def expire_last(db: AsyncSession) -> None:
        await db.execute(
            update(MediaUpload)
            .where(
                MediaUpload.id
                == select(Asset.upload_id).where(Asset.id == items[2]).scalar_subquery()
            )
            .values(authorization_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )

    await scene.owner(expire_last)
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "MEDIA_AUTHORIZATION_EXPIRED"
    assert '"position": 2' in body["state_message"]
    # Not even the first item's container was made.
    assert scene.instagram.calls == []


# Review: Instagram crops every carousel item to the first item's ratio, which could cut off a
# disclosure, so a carousel with mixed framing is refused rather than sent.


async def test_a_carousel_with_mixed_framing_is_refused_at_scheduling(scene: Scene) -> None:
    ig = scene.ig_account
    creative = await scene.creative(post_format="feed_image")
    square = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[
            await _photo(scene, creative),
            await _photo(scene, creative),
            await _photo(scene, creative, width=1080, height=1080),
        ],
        creative=creative,
    )
    vertical_video = await _refusal(
        scene,
        "multi_image",
        account=ig,
        asset_ids=[await _photo(scene, creative), await _video(scene)],
        creative=creative,
    )

    assert square.status_code == 409
    assert square.json()["details"] == {
        "reason": "CAROUSEL_MIXED_FRAMING",
        "position": 2,
        "width_px": 1080,
        "height_px": 1080,
        "first_width_px": 1080,
        "first_height_px": 1350,
    }
    assert vertical_video.json()["details"]["reason"] == "CAROUSEL_MIXED_FRAMING"
    assert vertical_video.json()["details"]["position"] == 1
    assert scene.instagram.calls == []


async def test_framing_within_one_percent_is_the_same_and_publishes(scene: Scene) -> None:
    # 1080x1349 is 4:5 within pixel rounding.
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative), await _photo(scene, creative, width=1080, height=1349)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert scene.instagram.sends() == 1


async def test_mixed_framing_found_before_sending_blocks_the_carousel(scene: Scene) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(3)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )

    async def reframe_second(db: AsyncSession) -> None:
        await db.execute(
            update(Asset).where(Asset.id == items[1]).values(width_px=1080, height_px=1080)
        )

    await scene.owner(reframe_second)
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "CAROUSEL_MIXED_FRAMING"
    assert '"position": 1' in body["state_message"]
    # Checked before anything is sent: not even the first item's container was made.
    assert scene.instagram.calls == []


async def test_a_facebook_multi_photo_post_may_mix_framing(scene: Scene) -> None:
    # Facebook's Page photo reference describes resizing, not cropping to the first photo.
    items = [
        await scene.add_upload(mime_type="image/jpeg", width=1080, height=1350),
        await scene.add_upload(mime_type="image/jpeg", width=1080, height=1080),
    ]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert scene.meta.sends() == 1


@pytest.mark.parametrize(
    ("shapes", "position"),
    [
        ([(1080, 1350), (1080, 1350), (2160, 2700)], None),
        ([(1080, 1350), (1080, 1337)], None),
        ([(1080, 1350), (1080, 1336)], 1),
        ([(1080, 1080), (1080, 1350)], 1),
        ([(1080, 1350), (1080, 1350), (1920, 1080)], 2),
        ([(1080, 1350)], None),
    ],
)
def test_carousel_framing_must_match_the_first_item(
    shapes: list[tuple[int, int]], position: int | None
) -> None:
    if position is None:
        check_carousel_framing(shapes)
        return
    with pytest.raises(PublicationBlockedError, match="crops every carousel item") as raised:
        check_carousel_framing(shapes)
    assert raised.value.reason == "CAROUSEL_MIXED_FRAMING"
    assert raised.value.details["position"] == position


# Review: every staged path checks the approval again, on a fresh clock, right before its
# publish mark: a refusal is BLOCKED with the guard's code, no mark, no visible call.


def _late(scene: Scene) -> Publishing:
    # The approval expires in an hour; the recheck's clock is two hours on (e.g. long uploads).
    scene.guard.expires_at = datetime.now(UTC) + timedelta(hours=1)
    return scene.publishing(clock=lambda: datetime.now(UTC) + timedelta(hours=2))


async def test_a_carousel_whose_approval_expires_before_the_mark_is_not_published(
    scene: Scene,
) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(2)]
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )

    await scene.run(publishing=_late(scene))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["attempts"][0]["publish_requested_at"] is None
    assert body["attempts"][0]["provider_container_id"] is not None
    assert "publish_container" not in scene.instagram.calls
    assert scene.instagram.sends() == 0


async def test_an_instagram_story_whose_approval_expires_before_the_mark_is_not_published(
    scene: Scene,
) -> None:
    creative = await scene.creative(post_format="story_image")
    story = await _photo(scene, creative, height=1920)
    published = await _schedule(
        scene, "story", account=scene.ig_account, asset_id=story, creative=creative
    )

    await scene.run(publishing=_late(scene))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["attempts"][0]["publish_requested_at"] is None
    assert scene.instagram.sends() == 0


async def test_a_multi_photo_post_whose_approval_expires_during_uploads_is_not_posted(
    scene: Scene,
) -> None:
    items = [await scene.add_upload() for _ in range(2)]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)

    await scene.run(publishing=_late(scene))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["attempts"][0]["publish_requested_at"] is None
    assert scene.meta.calls == ["upload_unpublished_photo", "upload_unpublished_photo"]
    assert scene.meta.sends() == 0


async def test_a_page_story_whose_approval_expires_before_the_mark_is_not_posted(
    scene: Scene,
) -> None:
    photo = await scene.add_upload(width=1080, height=1080)
    published = await _schedule(scene, "story", account=scene.account, asset_id=photo)

    await scene.run(publishing=_late(scene))

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_NOT_FRESH"
    assert body["attempts"][0]["publish_requested_at"] is None
    assert scene.meta.calls == ["upload_unpublished_photo"]


async def test_the_approval_must_cover_the_items_in_the_same_order(scene: Scene) -> None:
    creative = await scene.creative(post_format="feed_image")
    items = [await _photo(scene, creative) for _ in range(3)]
    reordered = await _refusal(
        scene,
        "multi_image",
        account=scene.ig_account,
        asset_ids=items,
        # Same cover image, the other two swapped: still another post.
        approved=[items[0], items[2], items[1]],
        creative=creative,
    )
    published = await _schedule(
        scene, "multi_image", account=scene.ig_account, asset_ids=items, creative=creative
    )
    approval = UUID(published["approval_id"])
    cleared = scene.guard.approvals[approval]
    # After scheduling the approval changes to a different order of the same items.
    scene.guard.approvals[approval] = replace(cleared, asset_ids=(items[0], items[2], items[1]))

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert reordered.status_code == 409
    assert reordered.json()["details"]["reason"] == "APPROVAL_MISMATCH"
    assert body["state"] == "BLOCKED"
    assert body["state_code"] == "APPROVAL_MISMATCH"
    assert scene.instagram.calls == []


@pytest.mark.parametrize(
    "body_changes",
    [
        {"content_type": "multi_image", "asset_ids": None},
        {"content_type": "multi_image", "asset_ids": "one"},
        {"content_type": "multi_image", "asset_ids": "repeated"},
        {"content_type": "image", "asset_ids": "two"},
    ],
)
async def test_carousel_requests_with_the_wrong_media_fields_are_rejected(
    scene: Scene, body_changes: dict[str, Any]
) -> None:
    creative = await scene.creative(post_format="feed_image")
    first, second = await _photo(scene, creative), await _photo(scene, creative)
    body = scene.body(
        creative,
        await scene.approve(creative, 1, first),
        content_type=body_changes["content_type"],
        asset_id=first,
        account=scene.ig_account,
    )
    shape = body_changes["asset_ids"]
    if shape is not None:
        values = {"one": [first], "repeated": [first, first], "two": [first, second]}[shape]
        body["asset_ids"] = [str(value) for value in values]
        if body_changes["content_type"] == "multi_image":
            del body["asset_id"]

    response = await scene.post(body)

    assert response.status_code == 422, response.text


# Instagram Stories.


@pytest.mark.parametrize(("mime_type", "kind"), [("image/jpeg", ContainerKind.STORY_IMAGE)])
async def test_an_instagram_image_story_is_sent_without_its_caption(
    scene: Scene, mime_type: str, kind: ContainerKind
) -> None:
    # Approved as a Story: refused as a feed image, fine as a Story. The caption is over
    # Instagram's hashtag limit, which does not matter because a Story is sent without it.
    hashtags = " ".join(f"#study{i}" for i in range(31))
    creative = await scene.creative(
        caption=f"Join the study. {hashtags}", post_format="story_image"
    )
    story = await _photo(scene, creative, mime_type=mime_type, height=1920)
    feed = await scene.post(
        scene.body(
            creative,
            await scene.approve(creative, 1, story),
            content_type="image",
            asset_id=story,
            account=scene.ig_account,
        )
    )
    published = await scene.publish(
        content_type="story", asset_id=story, account=scene.ig_account, creative_id=creative
    )
    await due_now(scene.connection, scene.world)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert feed.status_code == 409
    assert feed.json()["details"]["reason"] == "CONTENT_TYPE_NOT_APPROVED"
    assert body["state"] == "PUBLISHED"
    assert body["permalink_url"] is not None
    assert scene.instagram.seen_kinds == [kind]
    assert scene.instagram.seen_captions == [None]
    assert scene.instagram.sends() == 1


async def test_an_instagram_story_image_creative_publishes_as_a_story(scene: Scene) -> None:
    # NRC-15 made Instagram story_image creatives (9:16 JPEG) drafts only; NRC-32 publishes them.
    creative = await scene.creative(caption=None, channel="instagram", post_format="story_image")
    story = await _photo(scene, creative, height=1920)

    published = await _schedule(
        scene, "story", account=scene.ig_account, asset_id=story, creative=creative
    )
    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert scene.instagram.seen_kinds == [ContainerKind.STORY_IMAGE]
    assert scene.instagram.sends() == 1


async def test_an_instagram_video_story_waits_for_processing_then_publishes(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _schedule(
        scene, "story", account=scene.ig_account, asset_id=await _video(scene)
    )

    await scene.run()
    processing = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert processing["state"] == "SUBMITTING"
    assert processing["state_code"] == "INSTAGRAM_CONTAINER_IN_PROGRESS"
    assert body["state"] == "PUBLISHED"
    assert scene.instagram.seen_kinds == [ContainerKind.STORY_VIDEO]
    assert scene.instagram.sends() == 1


async def test_a_story_video_over_the_story_size_limit_is_refused(scene: Scene) -> None:
    big = await _video(scene, size_bytes=100 * 1024 * 1024 + 1)
    creative = await scene.creative(post_format="story_image")
    image = await _photo(scene, creative, size_bytes=8 * 1024 * 1024 + 1, height=1920)

    video_refusal = await _refusal(scene, "story", account=scene.ig_account, asset_id=big)
    image_refusal = await _refusal(
        scene, "story", account=scene.ig_account, asset_id=image, creative=creative
    )

    assert video_refusal.json()["details"]["reason"] == "MEDIA_TOO_LARGE"
    assert video_refusal.json()["details"]["max_bytes"] == 100 * 1024 * 1024
    # A Story image keeps Instagram's 8 MB image limit.
    assert image_refusal.json()["details"]["max_bytes"] == 8 * 1024 * 1024


# Facebook multi-photo posts.


async def test_a_facebook_multi_photo_post_uploads_unpublished_photos_then_one_feed_post(
    scene: Scene,
) -> None:
    items = [await scene.add_upload() for _ in range(3)]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    attempt = body["attempts"][0]
    post_id = next(iter(scene.meta.albums))
    assert body["state"] == "PUBLISHED"
    assert body["provider_post_id"] == post_id
    assert body["permalink_url"] == f"https://simulated-facebook.invalid/posts/{post_id}"
    assert scene.meta.calls == [
        "upload_unpublished_photo",
        "upload_unpublished_photo",
        "upload_unpublished_photo",
        "publish_multi_photo",
        "post_status",
    ]
    assert [url.split("?")[0].rsplit(".", 1)[0] for url in scene.meta.seen_urls] == [
        f"https://media.example.test/{_key(item)}" for item in items
    ]
    assert scene.meta.albums[post_id] == tuple(attempt["provider_child_ids"])
    assert scene.meta.seen_text == [CAPTION]
    assert attempt["publish_requested_at"] is not None
    assert scene.meta.sends() == 1


async def test_a_restart_during_photo_uploads_resumes_and_posts_once(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    items = [await scene.add_upload() for _ in range(3)]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)
    scene.meta.errors["upload_unpublished_photo"] = [OK, RuntimeError("worker killed")]

    await scene.run()
    crashed = (await scene.attempts(published["publication_id"]))[0]
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    # Before the publish mark nothing can be visible, so it goes on instead of turning UNKNOWN.
    assert crashed.provider_child_ids is not None
    assert len(crashed.provider_child_ids) == 1
    assert crashed.publish_requested_at is None
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["provider_child_ids"][0] == crashed.provider_child_ids[0]
    assert len(scene.meta.unpublished) == 3
    assert scene.meta.sends() == 1


async def test_a_crash_after_the_publish_mark_is_never_posted_again(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    items = [await scene.add_upload() for _ in range(2)]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)
    # Meta makes the post, then the worker dies before recording the answer.
    scene.meta.lose_answer.add("publish_multi_photo")
    scene.meta.errors["publish_multi_photo"] = [RuntimeError("worker killed mid-post")]

    await scene.run()
    crashed = (await scene.attempts(published["publication_id"]))[0]
    await expire_leases(connection, world)
    await due_now(connection, world)
    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    post_id = next(iter(scene.meta.albums))
    confirmed = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/reconcile",
        headers=scene.headers(),
        json={
            "resolution": "confirmed_published",
            "provider_post_id": post_id,
            "note": "Seen on the Page at 10:02 with both photos and the approved caption.",
        },
    )
    await scene.run()
    body = await _read(scene, published["publication_id"])

    # The mark was committed before the feed call, so the restart knew the post may be live.
    assert crashed.publish_requested_at is not None
    assert unknown["state"] == "UNKNOWN"
    assert unknown["state_code"] == "SUBMIT_INTERRUPTED"
    assert confirmed.status_code == 202, confirmed.text
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "operator"
    assert scene.meta.calls.count("publish_multi_photo") == 1
    assert len(scene.meta.albums) == 1


async def test_a_certain_refusal_of_the_feed_post_lifts_the_mark_and_keeps_the_photos(
    scene: Scene,
) -> None:
    items = [await scene.add_upload() for _ in range(2)]
    published = await _schedule(scene, "multi_image", account=scene.account, asset_ids=items)
    scene.meta.errors["publish_multi_photo"] = [
        MetaPublishError(FailureKind.RETRYABLE, "Please retry this request later.", code=2)
    ]

    await scene.run()

    body = await _read(scene, published["publication_id"])
    attempt = body["attempts"][0]
    assert body["state"] == "QUEUED"
    assert body["state_code"] == "PROVIDER_RETRY"
    assert attempt["publish_requested_at"] is None
    assert len(attempt["provider_child_ids"]) == 2
    assert scene.meta.albums == {}


async def test_facebook_multi_photo_limits_come_from_the_facebook_record(scene: Scene) -> None:
    # PNG is fine on a Page; eleven photos are not.
    eleven = await _refusal(
        scene,
        "multi_image",
        account=scene.account,
        asset_ids=[await scene.add_upload() for _ in range(11)],
    )
    video = await _refusal(
        scene,
        "multi_image",
        account=scene.account,
        asset_ids=[await scene.add_upload(), await _video(scene)],
    )

    assert eleven.json()["details"]["reason"] == "MEDIA_ITEM_COUNT"
    assert video.json()["details"]["reason"] == "MEDIA_TYPE_MISMATCH"
    assert video.json()["details"]["position"] == 1


# Facebook Page Stories.


async def test_a_facebook_photo_story_is_confirmed_from_the_page_story_list(
    scene: Scene,
) -> None:
    photo = await scene.add_upload(width=1080, height=1080)
    published = await _schedule(scene, "story", account=scene.account, asset_id=photo)

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert body["permalink_url"].startswith("https://simulated-facebook.invalid/stories/")
    assert scene.meta.calls == ["upload_unpublished_photo", "publish_photo_story", "story_status"]
    assert body["attempts"][0]["provider_media_id"] == next(iter(scene.meta.unpublished))
    assert scene.meta.sends() == 1


async def test_a_facebook_video_story_uploads_then_finishes(scene: Scene) -> None:
    published = await _schedule(scene, "story", account=scene.account, asset_id=await _video(scene))

    await scene.run()

    body = await _read(scene, published["publication_id"])
    assert body["state"] == "PUBLISHED"
    assert scene.meta.calls == [
        "start_video_story",
        "upload_reel",
        "finish_video_story",
        "story_status",
    ]
    assert scene.meta.sends() == 1


async def test_a_facebook_video_story_must_be_vertical_but_a_photo_story_need_not(
    scene: Scene,
) -> None:
    square_video = await _video(scene, width=1080, height=1080)
    square_photo = await scene.add_upload(width=1080, height=1080)

    video = await _refusal(scene, "story", account=scene.account, asset_id=square_video)
    photo = await _refusal(scene, "story", account=scene.account, asset_id=square_photo)

    assert video.json()["details"]["reason"] == "MEDIA_ASPECT_RATIO"
    assert photo.status_code == 202, photo.text


async def test_a_lost_story_answer_is_looked_up_by_the_recorded_photo_never_resent(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    published = await _schedule(
        scene, "story", account=scene.account, asset_id=await scene.add_upload()
    )
    scene.meta.lose_answer.add("publish_photo_story")
    scene.meta.errors["publish_photo_story"] = [
        MetaOutcomeUnknownError("No answer from Meta (ReadTimeout).")
    ]

    await scene.run()
    unknown = await _read(scene, published["publication_id"])
    await due_now(connection, world)
    await scene.run()
    body = await _read(scene, published["publication_id"])

    assert unknown["state"] == "UNKNOWN"
    assert unknown["attempts"][0]["provider_media_id"] is not None
    assert body["state"] == "PUBLISHED"
    assert body["attempts"][0]["outcome_source"] == "lookup"
    assert scene.meta.calls.count("publish_photo_story") == 1
    assert len(scene.meta.stories) == 1


# The frontend sees what each network takes.


async def test_both_networks_expose_carousels_and_stories_with_their_limits(scene: Scene) -> None:
    instagram = await scene.client.get(
        f"{API}/channel-accounts/{scene.ig_account}/capabilities", headers=scene.headers()
    )
    facebook = await scene.client.get(
        f"{API}/channel-accounts/{scene.account}/capabilities", headers=scene.headers()
    )

    ig, fb = instagram.json(), facebook.json()
    assert ig["capability_version"] == "instagram-v26.0-2026-12-03"
    assert fb["capability_version"] == "meta-v26.0-2026-12-02"
    for shown in (ig, fb):
        assert {"multi_image", "story"} <= set(shown["publishable_content_types"])
        carousel = next(r for r in shown["record"]["formats"] if r["content_type"] == "multi_image")
        assert (carousel["min_items"], carousel["max_items"]) == (2, 10)
    ig_carousel = next(r for r in ig["record"]["formats"] if r["content_type"] == "multi_image")
    assert ig_carousel["mime_types"] == ["image/jpeg", "video/mp4", "video/quicktime"]
