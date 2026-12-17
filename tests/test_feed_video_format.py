# The feed video post format (NRC-9): a 1:1, 4:5 or 16:9 uploaded video posted to a Facebook Page
# or Instagram as a feed post (content type video). A 9:16 video stays a short_video (Reel).
# No database: the format table, the capability rules, routing by shape and approval coverage.

import pytest
from sqlalchemy import Enum

from app.db.base import Base
from app.models import Asset
from app.models.enums import (
    FEED_VIDEO_ASPECT_RATIOS,
    FORMAT_SPECS,
    LINK_BRIEF_FIELDS,
    VIDEO_POST_FORMATS,
    Channel,
    MediaKind,
    PostFormat,
    ValidationInputKind,
    format_spec,
)
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.publications import PublicationContentType
from app.schemas.validation_only import MAX_MEDIA_BY_FORMAT
from app.services.approval_gate import required_kinds
from app.services.approval_placement import (
    CONTENT_TYPES_BY_FORMAT,
    DEFAULT_CONTENT_TYPE,
    approved_content_type,
)
from app.services.channel_capabilities import RECORDS, flow_sends, format_rule, parse_aspect_ratio
from app.services.providers.instagram_publisher import ContainerKind
from app.services.publication_checks import (
    BlockReason,
    PublicationBlockedError,
    check_post_format,
    item_limits,
)
from app.services.publication_search import FORMAT_LABEL
from app.services.video_formats import (
    CONTENT_TYPE_BY_FORMAT,
    post_format_for_video,
    video_problem,
    video_rule,
)
from app.workers.publications import _container_kind

CHANNELS = [Channel.FACEBOOK, Channel.INSTAGRAM]


def _video(width_px: int, height_px: int, *, seconds: int = 20, mime: str = "video/mp4") -> Asset:
    return Asset(mime_type=mime, width_px=width_px, height_px=height_px, duration_ms=seconds * 1000)


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        pytest.param(1080, 1920, PostFormat.SHORT_VIDEO, id="9:16"),
        pytest.param(720, 1280, PostFormat.SHORT_VIDEO, id="9:16-small"),
        pytest.param(1080, 1918, PostFormat.SHORT_VIDEO, id="9:16-within-1-percent"),
        pytest.param(1080, 1080, PostFormat.FEED_VIDEO, id="1:1"),
        pytest.param(1080, 1350, PostFormat.FEED_VIDEO, id="4:5"),
        pytest.param(1080, 1349, PostFormat.FEED_VIDEO, id="4:5-within-1-percent"),
        pytest.param(1920, 1080, PostFormat.FEED_VIDEO, id="16:9"),
        pytest.param(1280, 720, PostFormat.FEED_VIDEO, id="16:9-small"),
        pytest.param(1440, 1080, None, id="4:3"),
        pytest.param(1350, 1080, None, id="5:4"),
        pytest.param(1080, 2400, None, id="9:20"),
        pytest.param(2000, 1000, None, id="2:1"),
        pytest.param(1080, 1100, None, id="just-over-1-percent-from-1:1"),
        pytest.param(0, 1080, None, id="no-width"),
        pytest.param(1080, 0, None, id="no-height"),
        pytest.param(-1080, 1080, None, id="negative"),
    ],
)
def test_a_video_is_routed_to_its_post_format_by_shape(
    width: int, height: int, expected: PostFormat | None
) -> None:
    assert post_format_for_video(width, height) is expected


def test_routing_by_shape_answers_with_a_video_format_or_nothing() -> None:
    for width, height in [(1080, 1920), (1080, 1080), (1080, 1350), (1920, 1080), (1440, 1080)]:
        routed = post_format_for_video(width, height)
        assert routed is None or routed in VIDEO_POST_FORMATS


@pytest.mark.parametrize("channel", CHANNELS)
def test_each_channel_offers_a_feed_video_within_its_registry_rule(channel: Channel) -> None:
    spec = format_spec(channel, PostFormat.FEED_VIDEO)
    rule = video_rule(channel, PostFormat.FEED_VIDEO)

    assert spec is not None
    assert rule is not None
    assert (spec.media_kind, rule.content_type, rule.enabled) == (
        MediaKind.VIDEO,
        ContentType.VIDEO,
        True,
    )
    assert spec.mime_type in rule.mime_types
    assert spec.accepted_aspect_ratios == FEED_VIDEO_ASPECT_RATIOS == ("4:5", "1:1", "16:9")
    # The shapes are narrowest first, and the rule sets none of its own: a carousel's video item
    # meets the same rule, so the post format is what limits a feed video's shape.
    assert (rule.min_aspect_ratio, rule.max_aspect_ratio) == (None, None)
    assert [parse_aspect_ratio(shape) for shape in FEED_VIDEO_ASPECT_RATIOS] == sorted(
        parse_aspect_ratio(shape) for shape in FEED_VIDEO_ASPECT_RATIOS
    )
    assert parse_aspect_ratio(spec.aspect_ratio) in {
        parse_aspect_ratio(shape) for shape in spec.accepted_aspect_ratios
    }
    # A feed video carries no link on either channel, as for a Reel.
    assert spec.refused_fields == LINK_BRIEF_FIELDS


def test_only_a_feed_video_lists_several_shapes() -> None:
    several = {key for key, spec in FORMAT_SPECS.items() if len(spec.accepted_aspect_ratios) > 0}

    assert several == {(channel, PostFormat.FEED_VIDEO) for channel in CHANNELS}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize(
    ("width", "height"),
    [(1080, 1080), (1080, 1350), (1920, 1080), (1080, 1349), (1280, 720)],
)
def test_the_feed_video_rule_takes_each_of_its_shapes(
    channel: Channel, width: int, height: int
) -> None:
    assert video_problem(_video(width, height), video_rule(channel, PostFormat.FEED_VIDEO)) is None


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(1080, 1920, id="9:16-is-a-reel"),
        pytest.param(1440, 1080, id="4:3-inside-the-range"),
        pytest.param(1350, 1080, id="5:4-inside-the-range"),
        pytest.param(2000, 1000, id="2:1-too-wide"),
        pytest.param(1000, 1500, id="2:3-too-narrow"),
    ],
)
def test_the_feed_video_rule_refuses_any_other_shape(
    channel: Channel, width: int, height: int
) -> None:
    problem = video_problem(_video(width, height), video_rule(channel, PostFormat.FEED_VIDEO))

    assert problem is not None
    assert "width:height" in problem


def test_a_feed_video_meets_its_channels_file_type_and_duration() -> None:
    instagram = video_rule(Channel.INSTAGRAM, PostFormat.FEED_VIDEO)
    facebook = video_rule(Channel.FACEBOOK, PostFormat.FEED_VIDEO)

    assert video_problem(_video(1080, 1080, seconds=2), instagram) == (
        "must be at least 3 seconds long"
    )
    assert video_problem(_video(1080, 1080, seconds=901), instagram) == (
        "must be at most 900 seconds long"
    )
    assert video_problem(_video(1080, 1080, seconds=900), instagram) is None
    assert video_problem(_video(1080, 1080, mime="video/webm"), instagram) is not None
    # Meta states no duration limit for a Page video, so none is enforced here (the rule's note
    # says so); the type and shape still are.
    assert facebook is not None
    assert (facebook.min_duration_seconds, facebook.max_duration_seconds) == (None, None)
    assert video_problem(_video(1080, 1080, seconds=1200), facebook) is None
    assert video_problem(_video(1080, 1080, mime="video/quicktime"), facebook) is not None
    assert "shortcut:" in (facebook.note or "")


def test_a_reel_is_still_the_only_9_16_format() -> None:
    reel = video_rule(Channel.FACEBOOK, PostFormat.SHORT_VIDEO)

    assert video_problem(_video(1080, 1920), reel) is None
    assert video_problem(_video(1080, 1080), reel) is not None


def test_video_formats_map_to_their_registry_content_types() -> None:
    assert CONTENT_TYPE_BY_FORMAT[PostFormat.FEED_VIDEO] is ContentType.VIDEO
    assert CONTENT_TYPE_BY_FORMAT[PostFormat.SHORT_VIDEO] is ContentType.SHORT_VIDEO
    assert set(CONTENT_TYPE_BY_FORMAT) == VIDEO_POST_FORMATS
    for (_, post_format), spec in FORMAT_SPECS.items():
        assert (spec.media_kind is MediaKind.VIDEO) == (post_format in VIDEO_POST_FORMATS)


def test_every_offered_post_format_has_a_media_limit_for_validation_only_versions() -> None:
    # A format offered on a channel but missing here is a KeyError (a 500) on a client version.
    assert {post_format for _, post_format in FORMAT_SPECS} <= set(MAX_MEDIA_BY_FORMAT)
    assert MAX_MEDIA_BY_FORMAT[PostFormat.FEED_VIDEO] == 1


def test_a_feed_video_is_checked_as_a_video_before_it_is_approved() -> None:
    kinds = required_kinds(caption="c", post_format=PostFormat.FEED_VIDEO)

    assert ValidationInputKind.VIDEO in kinds
    assert ValidationInputKind.IMAGE not in kinds


# Approval coverage: a feed video approval publishes as a feed video only, and only it does.


def test_a_feed_video_approval_covers_the_video_content_type_only() -> None:
    assert CONTENT_TYPES_BY_FORMAT[PostFormat.FEED_VIDEO] == {ContentType.VIDEO}
    assert DEFAULT_CONTENT_TYPE[PostFormat.FEED_VIDEO] is ContentType.VIDEO
    assert approved_content_type(PostFormat.FEED_VIDEO, None) is ContentType.VIDEO
    assert approved_content_type(PostFormat.FEED_VIDEO, ContentType.VIDEO) is ContentType.VIDEO


@pytest.mark.parametrize(
    "requested",
    [
        ContentType.SHORT_VIDEO,
        ContentType.IMAGE,
        ContentType.MULTI_IMAGE,
        ContentType.STORY,
        ContentType.TEXT,
    ],
)
def test_a_feed_video_approval_does_not_cover_another_content_type(
    requested: ContentType,
) -> None:
    assert approved_content_type(PostFormat.FEED_VIDEO, requested) is None


@pytest.mark.parametrize(
    "post_format",
    [PostFormat.FEED_IMAGE, PostFormat.STORY_IMAGE, PostFormat.SHORT_VIDEO, PostFormat.TEXT],
)
def test_no_other_approval_covers_a_feed_video(post_format: PostFormat) -> None:
    assert approved_content_type(post_format, ContentType.VIDEO) is None


def test_the_post_format_check_refuses_a_feed_video_as_text_and_text_as_a_video() -> None:
    check_post_format(PostFormat.FEED_VIDEO, ContentType.VIDEO)
    with pytest.raises(PublicationBlockedError) as video_as_text:
        check_post_format(PostFormat.FEED_VIDEO, ContentType.TEXT)
    with pytest.raises(PublicationBlockedError) as text_as_video:
        check_post_format(PostFormat.TEXT, ContentType.VIDEO)

    for refused in (video_as_text, text_as_video):
        assert refused.value.reason == BlockReason.CONTENT_TYPE_MISMATCH.value
        assert refused.value.details["content_type"] in {"text", "video"}


# The registry, the publish API and the UI labels know the content type.


@pytest.mark.parametrize("network", [Network.FACEBOOK, Network.INSTAGRAM])
def test_the_registry_enables_the_video_content_type_on_both_meta_networks(
    network: Network,
) -> None:
    rule = format_rule(RECORDS[network], ContentType.VIDEO)

    assert rule is not None
    assert rule.enabled
    assert rule.max_items == 1
    assert flow_sends(network, ContentType.VIDEO)


def test_instagram_feed_video_limits_are_the_reels_limits() -> None:
    video = format_rule(RECORDS[Network.INSTAGRAM], ContentType.VIDEO)
    reel = format_rule(RECORDS[Network.INSTAGRAM], ContentType.SHORT_VIDEO)

    assert video is not None
    assert reel is not None
    for name in ("mime_types", "max_bytes", "min_duration_seconds", "max_duration_seconds"):
        assert getattr(video, name) == getattr(reel, name)


def test_the_publish_api_takes_video_and_the_ui_names_it() -> None:
    assert PublicationContentType.VIDEO.value == ContentType.VIDEO.value
    assert FORMAT_LABEL[ContentType.VIDEO] == "Feed video"


def test_a_vertical_video_still_fits_a_carousel_item_on_instagram() -> None:
    # A carousel item meets the single video rule's size and shape; the feed video rule sets no
    # shape, so enabling it did not narrow what a carousel takes.
    limits = item_limits(RECORDS[Network.INSTAGRAM], ContentType.MULTI_IMAGE, "video/mp4")

    assert limits is not None
    assert (limits.min_aspect_ratio, limits.max_aspect_ratio) == (None, None)


@pytest.mark.parametrize(
    ("content_type", "kind"),
    [
        (ContentType.VIDEO, ContainerKind.REELS),
        (ContentType.SHORT_VIDEO, ContainerKind.REELS),
        (ContentType.IMAGE, ContainerKind.IMAGE),
    ],
)
def test_an_instagram_feed_video_is_made_as_a_reel_container(
    content_type: ContentType, kind: ContainerKind
) -> None:
    assert _container_kind(content_type, None) is kind


# The new values need no migration: post formats and content types are stored as plain text and
# no database constraint lists them (as for short_video in NRC-9).


def test_no_constraint_lists_the_post_formats_or_content_types() -> None:
    assert max(len(member.value) for member in PostFormat) <= 32
    enums = [
        (table.name, column.name, column.type)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, Enum)
    ]
    assert enums
    # Every enum is VARCHAR with no CHECK, so a new member needs no migration.
    assert all(not kind.native_enum and not kind.create_constraint for _, _, kind in enums)
    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            sql = str(getattr(constraint, "sqltext", ""))
            assert "post_format" not in sql, f"{table.name}: {sql}"
            # publications.media_matches_content_type names 'text' only: any other content type,
            # a video included, needs an asset, which a feed video has.
            assert not any(
                f"'{member.value}'" in sql for member in PostFormat if member is not PostFormat.TEXT
            ), sql
            assert "short_video" not in sql, f"{table.name}: {sql}"
