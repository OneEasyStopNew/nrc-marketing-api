# The short video post format (NRC-9): a Reel on Facebook and Instagram. Its per-channel limits
# come from the capability registry's short_video rule; it takes an uploaded video and is never
# sent for image generation.

from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.media_types import VIDEO_EXTENSIONS
from app.models.enums import (
    FORMAT_SPECS,
    LINK_BRIEF_FIELDS,
    VIDEO_POST_FORMATS,
    Channel,
    MediaKind,
    PostFormat,
    format_spec,
)
from app.schemas.channel_capabilities import ContentType
from app.services.channel_capabilities import parse_aspect_ratio
from app.services.video_formats import CONTENT_TYPE_BY_FORMAT, video_rule
from tests.conftest import AuthHeaders, Sessions, World, _creative, _post_job

CREATIVES = "/v1/marketing/creatives"


def _draft(world: World, **fields: Any) -> dict[str, Any]:
    return {
        "study_id": str(world.a.study_id),
        "prompt": "A nurse explains in 30 seconds what taking part in the study involves.",
        "language": "en",
        "channel": "facebook",
        "post_format": "short_video",
        **fields,
    }


# Threads, LinkedIn and X offer no creative formats of their own (app.models.enums.Channel).
@pytest.mark.parametrize("channel", [Channel.FACEBOOK, Channel.INSTAGRAM])
def test_each_channel_offers_a_short_video_within_its_registry_rule(channel: Channel) -> None:
    spec = format_spec(channel, PostFormat.SHORT_VIDEO)
    rule = video_rule(channel, PostFormat.SHORT_VIDEO)

    assert spec is not None
    assert rule is not None
    assert (spec.media_kind, rule.content_type, rule.enabled) == (
        MediaKind.VIDEO,
        ContentType.SHORT_VIDEO,
        True,
    )
    # The stored type is one uploads take and the channel accepts.
    assert spec.mime_type in VIDEO_EXTENSIONS
    assert spec.mime_type in rule.mime_types
    # The framing the format shows is inside the channel's width:height range.
    shape = parse_aspect_ratio(spec.aspect_ratio)
    assert rule.min_aspect_ratio is not None
    assert rule.max_aspect_ratio is not None
    assert parse_aspect_ratio(rule.min_aspect_ratio) <= shape
    assert shape <= parse_aspect_ratio(rule.max_aspect_ratio)
    # A Reel carries no link on either channel.
    assert spec.refused_fields == LINK_BRIEF_FIELDS


def test_video_formats_and_specs_agree_on_what_is_a_video() -> None:
    for (_, post_format), spec in FORMAT_SPECS.items():
        assert (spec.media_kind is MediaKind.VIDEO) == (post_format in VIDEO_POST_FORMATS)
    assert set(CONTENT_TYPE_BY_FORMAT) == VIDEO_POST_FORMATS
    # An image format has no video rule.
    assert video_rule(Channel.FACEBOOK, PostFormat.FEED_IMAGE) is None


async def test_context_lists_the_short_video_with_each_channels_duration_limits(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(
        "/v1/marketing/context", headers=auth("creator-a", world.a.tenant_id)
    )

    formats = {
        (item["channel"], item["post_format"]): item for item in response.json()["post_formats"]
    }
    facebook = formats[("facebook", "short_video")]
    instagram = formats[("instagram", "short_video")]
    assert (facebook["media_kind"], facebook["mime_type"], facebook["aspect_ratio"]) == (
        "video",
        "video/mp4",
        "9:16",
    )
    # From the registry: a Page Reel is 3-90 s, an Instagram Reel 3-900 s.
    assert (facebook["min_duration_seconds"], facebook["max_duration_seconds"]) == (3, 90)
    assert (instagram["min_duration_seconds"], instagram["max_duration_seconds"]) == (3, 900)
    image = formats[("facebook", "feed_image")]
    assert (image["media_kind"], image["min_duration_seconds"], image["max_duration_seconds"]) == (
        "image",
        None,
        None,
    )


async def test_a_short_video_draft_is_created_and_refuses_link_fields(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    headers = auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex})
    created = await client.post(CREATIVES, headers=headers, json=_draft(world))
    with_link = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world, destination_url="https://example.org/synthetic-study"),
    )

    assert created.status_code == 201, created.text
    assert created.json()["post_format"] == "short_video"
    assert with_link.status_code == 422
    assert with_link.json()["details"]["fields"][0]["type"] == "not_on_channel"


async def test_a_short_video_is_never_sent_for_image_generation(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # The brief passed validation, so only the format can refuse it.
    creative_id = await _creative(client, auth, world.a, sessions, post_format="short_video")

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    body = response.json()
    assert (body["code"], body["details"]) == (
        "GENERATION_NOT_ELIGIBLE",
        {"reason": "VIDEO_FORMAT_NOT_GENERATED"},
    )
