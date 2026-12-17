"""Which post format a client's upload gets (NRC-40), without a database.

The session is a SIMULATED stand-in that answers the one width/height lookup.
"""

from dataclasses import dataclass
from typing import Any, cast
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models.enums import Channel, PostFormat
from app.models.validation_only import MediaKind
from app.services.validation_only.ports import MediaInput
from app.services.validation_only.post_formats import post_format_for_media, video_post_format

NO_DB = cast(AsyncSession, object())
NO_CTX = cast(TenantContext, type("Ctx", (), {"tenant_id": uuid4()})())


@dataclass(frozen=True, slots=True)
class _Row:
    width_px: int
    height_px: int


@dataclass(frozen=True, slots=True)
class _Result:
    row: _Row

    def one(self) -> _Row:
        return self.row


@dataclass(slots=True)
class ShapeDb:
    row: _Row
    lookups: int = 0

    async def execute(self, statement: object) -> _Result:
        self.lookups += 1
        return _Result(self.row)


def _media(kind: MediaKind) -> MediaInput:
    mime = "video/mp4" if kind is MediaKind.VIDEO else "image/png"
    return MediaInput(0, uuid4(), kind, mime, "1" * 64, "v-1")


@pytest.mark.parametrize("channel", [Channel.FACEBOOK, Channel.INSTAGRAM])
@pytest.mark.parametrize(("width", "height"), [(1080, 1920), (720, 1280), (540, 960)])
def test_a_9_16_video_is_a_reel(channel: Channel, width: int, height: int) -> None:
    assert video_post_format(channel, width, height) is PostFormat.SHORT_VIDEO


@pytest.mark.parametrize(
    ("width", "height"),
    [(1080, 1080), (1080, 1350), (1920, 1080), (1080, 1918)],
    ids=["1:1", "4:5", "16:9", "not-quite-9:16"],
)
def test_any_other_shape_keeps_feed_image(width: int, height: int) -> None:
    assert video_post_format(Channel.FACEBOOK, width, height) is PostFormat.FEED_IMAGE


def test_a_channel_without_a_reel_format_keeps_feed_image() -> None:
    assert video_post_format(Channel.LINKEDIN, 1080, 1920) is PostFormat.FEED_IMAGE


async def test_a_9_16_upload_asked_as_feed_image_gets_short_video() -> None:
    db = ShapeDb(_Row(1080, 1920))

    chosen = await post_format_for_media(
        cast(Any, db), NO_CTX, Channel.FACEBOOK, PostFormat.FEED_IMAGE, [_media(MediaKind.VIDEO)]
    )

    assert (chosen, db.lookups) == (PostFormat.SHORT_VIDEO, 1)


async def test_a_16_9_upload_keeps_feed_image_even_when_asked_as_short_video() -> None:
    db = ShapeDb(_Row(1920, 1080))

    chosen = await post_format_for_media(
        cast(Any, db), NO_CTX, Channel.FACEBOOK, PostFormat.SHORT_VIDEO, [_media(MediaKind.VIDEO)]
    )

    assert chosen is PostFormat.FEED_IMAGE


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (PostFormat.FEED_IMAGE, PostFormat.FEED_IMAGE),
        # A replacement that drops the video is a feed post again.
        (PostFormat.SHORT_VIDEO, PostFormat.FEED_IMAGE),
        (PostFormat.STORY_IMAGE, PostFormat.STORY_IMAGE),
    ],
)
async def test_media_without_a_video_never_looks_up_a_shape(
    requested: PostFormat, expected: PostFormat
) -> None:
    chosen = await post_format_for_media(
        NO_DB, NO_CTX, Channel.FACEBOOK, requested, [_media(MediaKind.IMAGE)]
    )

    assert chosen is expected


async def test_a_format_other_than_feed_or_reel_is_kept_as_asked() -> None:
    chosen = await post_format_for_media(
        NO_DB, NO_CTX, Channel.FACEBOOK, PostFormat.STORY_IMAGE, [_media(MediaKind.VIDEO)]
    )

    assert chosen is PostFormat.STORY_IMAGE
