# NRC-32: a publication goes out in the placement the reviewer approved. The approved manifest's
# post_format decides feed or Story at scheduling, at dispatch and at retry, with NRC-12's real
# guard (no FakeGuard). Meta is faked (FakeMeta; no network).

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.models import Publication
from app.models.enums import PostFormat
from app.schemas.channel_capabilities import ContentType
from app.services.approval_placement import (
    CONTENT_TYPES_BY_FORMAT,
    DEFAULT_CONTENT_TYPE,
    approved_content_type,
)
from app.services.publication_approval import build_approval_guard
from app.workers.publications import Publishing
from tests.approval_flow import (
    CAPTION,
    CLEAN_PROMPT,
    add_image,
    decide,
    get_manifest,
    image_pin,
    image_run,
    validate,
)
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import API, Api

IMAGE_BUCKET = "synthetic-test"


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    built = Scene(
        client,
        auth,
        connection,
        world,
        sessions,
        FakeGuard(),
        FakeMeta(),
        FakeMedia(bucket=IMAGE_BUCKET),
    )
    await built.build()
    api = Api(client, auth, world.a.tenant_id)
    group = await api.new_group("Brand North reviewers")
    await api.member(group, "reviewer-a")
    await api.grant(group, built.set_id, "view")
    return built


async def _approved(scene: Scene, post_format: str) -> dict[str, Any]:
    # A Facebook creative in post_format with brief, caption and image validated, approved by
    # reviewer-a for the scene's Page. A text post (NRC-14) has no image, so none is added.
    tenant = scene.world.a
    created = await scene.client.post(
        f"{API}/creatives",
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": post_format,
        },
    )
    assert created.status_code == 201, created.text
    creative = created.json()["id"]
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative, 1, kind, scene.sessions
        )
    asset_id = None
    if post_format != PostFormat.TEXT:
        async with owner_session(scene.connection, tenant.tenant_id) as db:
            asset_id, checksum = await add_image(db, tenant, creative, 1)
            db.add(image_run(tenant, creative, 1, checksum, pin=await image_pin(db, asset_id)))
    view = await get_manifest(
        scene.client, scene.auth, tenant.tenant_id, creative, account=scene.account
    )
    assert view["approvable"], view["blockers"]
    assert view["manifest"]["placement"]["post_format"] == post_format
    decided = await decide(scene.client, scene.auth, tenant.tenant_id, view)
    assert decided.status_code == 201, decided.text
    return {
        "creative_id": UUID(creative),
        "asset_id": asset_id,
        "approval_id": UUID(decided.json()["approval_id"]),
        "manifest_sha256": view["manifest_sha256"],
    }


def _body(scene: Scene, approved: dict[str, Any], content_type: str | None) -> dict[str, object]:
    body = scene.body(
        approved["creative_id"],
        approved["approval_id"],
        content_type=content_type or "image",
        asset_id=approved["asset_id"],
    )
    body["approval_manifest_hash"] = approved["manifest_sha256"]
    if content_type is None:
        del body["content_type"]
    return body


def _real_guard(scene: Scene) -> Publishing:
    guard = build_approval_guard()
    assert guard is not None
    return scene.publishing(guard=guard)


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


@pytest.mark.parametrize(
    ("post_format", "content_type", "approved_types"),
    [
        ("feed_image", "story", ["image", "multi_image", "short_video"]),
        ("story_image", "image", ["story"]),
        # NRC-9: a feed video is its own content type, which no image format covers.
        ("feed_image", "video", ["image", "multi_image", "short_video"]),
        ("story_image", "video", ["story"]),
    ],
)
async def test_a_publication_in_another_placement_than_approved_is_refused(
    scene: Scene, post_format: str, content_type: str, approved_types: list[str]
) -> None:
    approved = await _approved(scene, post_format)

    refused = await scene.post(_body(scene, approved, content_type))

    assert refused.status_code == 409, refused.text
    body = refused.json()
    assert body["code"] == "PUBLICATION_NOT_ALLOWED"
    assert body["details"] == {
        "reason": "CONTENT_TYPE_NOT_APPROVED",
        "approval_id": str(approved["approval_id"]),
        "post_format": post_format,
        "content_type": content_type,
        "approved_content_types": approved_types,
    }
    async with scene.sessions() as db:
        assert await db.scalar(select(Publication.id)) is None


@pytest.mark.parametrize(
    ("post_format", "content_type", "meta_calls"),
    [
        ("feed_image", "image", ["publish_photo", "post_status"]),
        (
            "story_image",
            "story",
            ["upload_unpublished_photo", "publish_photo_story", "story_status"],
        ),
    ],
)
async def test_a_publication_in_the_approved_placement_is_published(
    scene: Scene, post_format: str, content_type: str, meta_calls: list[str]
) -> None:
    approved = await _approved(scene, post_format)

    created = await scene.post(_body(scene, approved, content_type))
    assert created.status_code == 202, created.text
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, created.json()["publication_id"])
    assert (body["content_type"], body["state"]) == (content_type, "PUBLISHED")
    assert scene.meta.calls == meta_calls
    assert scene.guard.calls == []


@pytest.mark.parametrize(
    ("post_format", "derived"), [("feed_image", "image"), ("story_image", "story")]
)
async def test_a_publication_without_content_type_takes_the_approved_format(
    scene: Scene, post_format: str, derived: str
) -> None:
    approved = await _approved(scene, post_format)

    created = await scene.post(_body(scene, approved, None))

    assert created.status_code == 202, created.text
    assert created.json()["content_type"] == derived
    async with scene.sessions() as db:
        stored = await db.scalar(select(Publication.content_type))
    assert stored == ContentType(derived)


async def test_a_publication_without_content_type_or_the_approved_media_is_refused(
    scene: Scene,
) -> None:
    # Allowed by the schema since a text post has no media; the guard still wants the image.
    approved = await _approved(scene, "story_image")
    body = _body(scene, approved, None)
    del body["asset_id"]

    response = await scene.post(body)

    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "APPROVAL_MISMATCH"
    async with scene.sessions() as db:
        assert await db.scalar(select(Publication.id)) is None


@pytest.mark.parametrize("content_type", [None, "text"])
async def test_an_approved_text_post_is_published_as_text(
    scene: Scene, content_type: str | None
) -> None:
    approved = await _approved(scene, "text")
    body = scene.body(approved["creative_id"], approved["approval_id"])
    body["approval_manifest_hash"] = approved["manifest_sha256"]
    if content_type is None:
        del body["content_type"]

    created = await scene.post(body)
    assert created.status_code == 202, created.text
    assert created.json()["content_type"] == "text"
    await scene.run(publishing=_real_guard(scene))

    published = await _read(scene, created.json()["publication_id"])
    assert (published["content_type"], published["state"]) == ("text", "PUBLISHED")
    assert scene.meta.calls == ["publish_text", "post_status"]
    assert scene.guard.calls == []


@pytest.mark.parametrize("content_type", ["image", "story"])
async def test_an_approved_text_post_is_not_published_with_media(
    scene: Scene, content_type: str
) -> None:
    # check_version_format refuses it before the guard, as the version is a text post.
    approved = await _approved(scene, "text")
    body = scene.body(
        approved["creative_id"],
        approved["approval_id"],
        content_type=content_type,
        asset_id=uuid4(),
    )
    body["approval_manifest_hash"] = approved["manifest_sha256"]

    refused = await scene.post(body)

    assert refused.status_code == 409, refused.text
    assert refused.json()["details"] == {
        "reason": "CONTENT_TYPE_MISMATCH",
        "content_type": content_type,
        "post_format": "text",
    }
    assert scene.meta.calls == []


async def test_a_mismatch_written_to_the_database_is_blocked_at_dispatch_and_on_retry(
    scene: Scene,
) -> None:
    # A row the API would refuse, as one scheduled before this check existed could be: a feed
    # approval with content_type story. The worker blocks it before any Meta call.
    approved = await _approved(scene, "feed_image")
    created = await scene.post(_body(scene, approved, "image"))
    assert created.status_code == 202, created.text
    publication_id = created.json()["publication_id"]
    async with owner_session(scene.connection, scene.tenant) as db:
        await db.execute(
            update(Publication)
            .where(Publication.id == UUID(publication_id))
            .values(content_type=ContentType.STORY)
        )

    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, publication_id)
    assert (body["state"], body["state_code"]) == ("BLOCKED", "CONTENT_TYPE_NOT_APPROVED")
    assert body["attempts"][0]["submitted_at"] is None
    assert scene.meta.calls == []
    assert scene.meta.sends() == 0
    retried = await scene.client.post(
        f"{PUBLICATIONS}/{publication_id}/retry",
        headers=scene.headers(**{"If-Match": f'"{body["version"]}"'}),
    )
    assert retried.status_code == 409, retried.text
    assert retried.json()["details"]["reason"] == "CONTENT_TYPE_NOT_APPROVED"


def test_every_post_format_has_its_content_types_and_a_default_it_covers() -> None:
    for post_format in PostFormat:
        default = DEFAULT_CONTENT_TYPE[post_format]
        assert default in CONTENT_TYPES_BY_FORMAT[post_format]
        assert approved_content_type(post_format, None) is default
    assert CONTENT_TYPES_BY_FORMAT[PostFormat.STORY_IMAGE] == {ContentType.STORY}
    assert CONTENT_TYPES_BY_FORMAT[PostFormat.SHORT_VIDEO] == {ContentType.SHORT_VIDEO}
    assert ContentType.STORY not in CONTENT_TYPES_BY_FORMAT[PostFormat.FEED_IMAGE]
    assert approved_content_type(PostFormat.FEED_IMAGE, ContentType.STORY) is None
    assert approved_content_type(PostFormat.STORY_IMAGE, ContentType.IMAGE) is None
    assert CONTENT_TYPES_BY_FORMAT[PostFormat.TEXT] == {ContentType.TEXT}
    assert approved_content_type(PostFormat.TEXT, None) is ContentType.TEXT
    assert approved_content_type(PostFormat.FEED_IMAGE, ContentType.TEXT) is None
    assert approved_content_type(PostFormat.TEXT, ContentType.IMAGE) is None
