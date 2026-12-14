# Publishing a Facebook text post (NRC-14): the caption goes to the Page feed as the message, and
# content_type must fit the version's post format both ways.

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.models.enums import PostFormat
from app.schemas.channel_capabilities import ContentType
from app.services.publication_checks import (
    BlockReason,
    PublicationBlockedError,
    check_post_format,
)
from tests.conftest import AuthHeaders, Sessions, World
from tests.publication_world import CAPTION, PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def app_overrides(guard: FakeGuard) -> dict[Callable[..., object], Callable[..., object]]:
    settings: Settings = get_settings()
    return {get_approval_guard: lambda: guard, get_settings: lambda: settings}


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


@pytest.mark.parametrize(
    ("post_format", "content_type", "allowed"),
    [
        (PostFormat.TEXT, ContentType.TEXT, True),
        (PostFormat.TEXT, ContentType.IMAGE, False),
        (PostFormat.TEXT, ContentType.MULTI_IMAGE, False),
        (PostFormat.FEED_IMAGE, ContentType.TEXT, False),
        (PostFormat.FEED_IMAGE, ContentType.IMAGE, True),
        (PostFormat.STORY_IMAGE, ContentType.TEXT, False),
        (PostFormat.STORY_IMAGE, ContentType.STORY, True),
    ],
)
def test_content_type_must_fit_the_post_format(
    post_format: PostFormat, content_type: ContentType, allowed: bool
) -> None:
    if allowed:
        check_post_format(post_format, content_type)
        return
    with pytest.raises(PublicationBlockedError, match="content type does not fit") as raised:
        check_post_format(post_format, content_type)
    assert raised.value.reason == BlockReason.CONTENT_TYPE_MISMATCH
    assert raised.value.details == {
        "content_type": content_type.value,
        "post_format": post_format.value,
    }


async def test_a_text_post_goes_to_the_page_feed_with_the_caption_as_message(
    scene: Scene,
) -> None:
    creative = await scene.creative(post_format="text")
    published = await scene.publish(creative_id=creative)

    assert await scene.run() == 1

    body = await _read(scene, published["publication_id"])
    assert (body["state"], body["content_type"]) == ("PUBLISHED", "text")
    assert body["provider_post_id"] == next(iter(scene.meta.posts))
    assert scene.meta.calls == ["publish_text", "post_status"]
    assert scene.meta.seen_text == [CAPTION]
    assert scene.meta.seen_urls == []


async def test_a_text_post_cannot_be_sent_as_an_image(scene: Scene) -> None:
    creative = await scene.creative(post_format="text")
    asset_id = uuid4()
    approval = await scene.approve(creative, 1, asset_id)

    response = await scene.post(
        scene.body(creative, approval, content_type="image", asset_id=asset_id)
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    assert response.json()["details"] == {
        "reason": "CONTENT_TYPE_MISMATCH",
        "content_type": "image",
        "post_format": "text",
    }
    assert scene.meta.calls == []


async def test_an_image_post_cannot_be_sent_as_text(scene: Scene) -> None:
    creative = await scene.creative(post_format="feed_image")
    approval = await scene.approve(creative, 1, None)

    response = await scene.post(scene.body(creative, approval, content_type="text"))

    assert response.status_code == 409, response.text
    assert response.json()["details"] == {
        "reason": "CONTENT_TYPE_MISMATCH",
        "content_type": "text",
        "post_format": "feed_image",
    }
    assert scene.meta.calls == []
