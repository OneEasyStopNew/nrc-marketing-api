"""Publishing to an Instagram professional account through the Graph API (NRC-15 single image
and Reels, NRC-32 carousels and Stories). Worker only.

Instagram API with Facebook Login, the linked Page's token, host graph.facebook.com, version
pinned by META_GRAPH_VERSION (v26.0; v27.0 is current, these endpoints are the same). Docs
checked 1 Dec 2026:
- create a container: POST /{ig-user-id}/media with image_url (image) or media_type=REELS,
  video_url and share_to_feed (Reel), plus caption -> {id: container id}
  https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
- carousel (NRC-32, docs checked 2 Dec 2026): one item container per image (image_url) or video
  (media_type=VIDEO, video_url), each with is_carousel_item=true and no caption; then
  POST /{ig-user-id}/media media_type=CAROUSEL, children=<comma-separated item container ids>,
  caption. Up to 20 items, images and videos mixed; a carousel counts as one post for the quota.
  https://developers.facebook.com/docs/instagram-platform/content-publishing/
- Story (NRC-32): POST /{ig-user-id}/media media_type=STORIES with image_url or video_url; the
  reference documents no caption for Stories, so none is sent.
- container status: GET /{container-id}?fields=status_code,status; status_code is IN_PROGRESS,
  FINISHED, PUBLISHED, ERROR or EXPIRED (not published within 24 h); status holds the error
  subcode when ERROR. Poll about once a minute for up to five minutes.
  https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-container
- publish: POST /{ig-user-id}/media_publish creation_id -> {id: IG media id}
  https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media_publish
- quota: GET /{ig-user-id}/content_publishing_limit?fields=quota_usage,config
  -> {data: [{quota_usage, config: {quota_total, quota_duration}}]}
  https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit
- confirmation: GET /{ig-media-id}?fields=id,permalink,owner
  https://developers.facebook.com/docs/instagram-platform/reference/instagram-media
- error subcodes: https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/error-codes

Only media_publish can make anything visible. Creating a container publishes nothing (an unused
one expires after 24 hours), so a lost answer there is safe to retry; a lost media_publish
answer is an unknown outcome, reconciled by the recorded container id and never resent.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol

import httpx
from pydantic import Field, SecretStr

from app.models.publications import GRAPH_ID_PATTERN as GRAPH_ID
from app.services.providers.meta_publisher import (
    AMBIGUOUS_CODES,
    ErrorDetails,
    FailureKind,
    GraphCaller,
    GraphModel,
    MetaPublishError,
    PostStatus,
    classify,
    parse_accepted,
    parse_body,
)


class ContainerKind(StrEnum):
    IMAGE = "IMAGE"
    REELS = "REELS"
    # NRC-32: carousel items (is_carousel_item) and Stories.
    CAROUSEL_IMAGE = "CAROUSEL_IMAGE"
    CAROUSEL_VIDEO = "CAROUSEL_VIDEO"
    STORY_IMAGE = "STORY_IMAGE"
    STORY_VIDEO = "STORY_VIDEO"


# The form fields that make each kind of container (besides the media URL and the caption).
_CONTAINER_FIELDS: Final[Mapping[ContainerKind, Mapping[str, str]]] = MappingProxyType(
    {
        ContainerKind.IMAGE: MappingProxyType({}),
        ContainerKind.REELS: MappingProxyType({"media_type": "REELS", "share_to_feed": "true"}),
        ContainerKind.CAROUSEL_IMAGE: MappingProxyType({"is_carousel_item": "true"}),
        ContainerKind.CAROUSEL_VIDEO: MappingProxyType(
            {"media_type": "VIDEO", "is_carousel_item": "true"}
        ),
        ContainerKind.STORY_IMAGE: MappingProxyType({"media_type": "STORIES"}),
        ContainerKind.STORY_VIDEO: MappingProxyType({"media_type": "STORIES"}),
    }
)
VIDEO_KINDS: Final = frozenset(
    {ContainerKind.REELS, ContainerKind.CAROUSEL_VIDEO, ContainerKind.STORY_VIDEO}
)
# Only feed images and Reels take a caption here: carousel items do not (the carousel does), and
# the reference documents none for Stories.
CAPTIONED_KINDS: Final = frozenset({ContainerKind.IMAGE, ContainerKind.REELS})


class ContainerPhase(StrEnum):
    """status_code of an IG container."""

    IN_PROGRESS = "IN_PROGRESS"
    # Ready to publish; nothing is visible yet.
    FINISHED = "FINISHED"
    PUBLISHED = "PUBLISHED"
    ERROR = "ERROR"
    # Not published within 24 hours: it can never be published.
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class ContainerStatus:
    phase: ContainerPhase
    # The error subcode Instagram put in status when phase is ERROR, if it gave one.
    error_subcode: int | None
    trace_id: str | None

    @property
    def message(self) -> str:
        known = None if self.error_subcode is None else ERROR_MESSAGES.get(self.error_subcode)
        return known or "Instagram could not process the media."


@dataclass(frozen=True, slots=True)
class PublishingQuota:
    used: int
    total: int
    window_seconds: int
    trace_id: str | None

    @property
    def exhausted(self) -> bool:
        return self.used >= self.total


@dataclass(frozen=True, slots=True)
class PublishReceipt:
    media_id: str
    trace_id: str | None


class InstagramPublisher(Protocol):
    """What dispatch needs from Instagram. Implementations: HttpInstagramPublisher (live),
    SimulatedInstagramPublisher (local and demo), and the scripted fake in the tests."""

    @property
    def simulated(self) -> bool: ...

    async def create_container(
        self,
        ig_user_id: str,
        token: SecretStr,
        kind: ContainerKind,
        media_url: str,
        caption: str | None,
    ) -> str: ...

    async def create_carousel(
        self,
        ig_user_id: str,
        token: SecretStr,
        children: Sequence[str],
        caption: str | None,
    ) -> str: ...

    async def container_status(self, container_id: str, token: SecretStr) -> ContainerStatus: ...

    async def publishing_quota(self, ig_user_id: str, token: SecretStr) -> PublishingQuota: ...

    async def publish_container(
        self, ig_user_id: str, token: SecretStr, container_id: str
    ) -> PublishReceipt: ...

    async def media_status(
        self, ig_user_id: str, media_id: str, token: SecretStr
    ) -> PostStatus: ...


# Instagram error subcodes (Graph error_subcode) and what they mean for us. Messages are ours, so
# a person sees a clear reason instead of Meta's text.
ERROR_MESSAGES: Final[Mapping[int, str]] = MappingProxyType(
    {
        2207001: "Instagram had a server error. It is retried.",
        2207003: "Instagram timed out downloading the media. It is retried.",
        2207004: "The image is larger than Instagram accepts (8 MB).",
        2207005: "Instagram does not accept this image format (JPEG only).",
        2207006: "Instagram could not find the media. It is retried with a new container.",
        2207008: "The Instagram container expired or does not exist; a new one is made.",
        2207009: "The image's width:height is outside Instagram's 4:5 to 1.91:1.",
        2207010: "The caption is over Instagram's limits (2,200 characters, 30 hashtags, 20 "
        "@mentions).",
        2207020: "The Instagram media expired; a new container is made.",
        2207023: "Instagram does not know this media type.",
        2207026: "Instagram does not accept this video (MP4 or MOV, H.264/HEVC, 3 s to 15 min, "
        "see the Reels specs).",
        2207027: "The media is not ready to publish yet. It is retried.",
        2207032: "Instagram could not create the media. It is retried.",
        2207040: "The caption has more than 20 @mentions.",
        2207042: "The Instagram account reached its daily publishing limit.",
        2207050: "The Instagram account is restricted or needs attention: sign in to the "
        "Instagram app and complete what it asks, then retry.",
        2207051: "Instagram flagged this publishing action as spam.",
        2207052: "Instagram could not fetch the media from its URL. It is retried.",
        2207053: "Instagram had an upload error. It is retried with a new container.",
    }
)
_RETRYABLE: Final = frozenset(
    {2207001, 2207003, 2207006, 2207008, 2207020, 2207027, 2207032, 2207052, 2207053}
)
DAILY_LIMIT_SUBCODE: Final = 2207042
# The container cannot be used again: the next try makes a new one (nothing was published).
CONTAINER_GONE: Final = frozenset({2207006, 2207008, 2207020, 2207053})
# Instagram's server-error code: after media_publish the post may exist.
_PUBLISH_AMBIGUOUS: Final = AMBIGUOUS_CODES | {-1}
_SUBCODE: Final = re.compile(r"(?<![0-9])(2207[0-9]{3})(?![0-9])")
_STATUS_SCAN_CHARS: Final = 500


def classify_instagram(details: ErrorDetails) -> FailureKind:
    subcode = details.error_subcode
    if subcode == DAILY_LIMIT_SUBCODE:
        return FailureKind.THROTTLED
    if subcode in _RETRYABLE:
        return FailureKind.RETRYABLE
    if subcode in ERROR_MESSAGES:
        # Media, caption, spam or account problems: resending the same will not help.
        return FailureKind.REJECTED
    return classify(details)


def container_phase(status_code: str | None) -> ContainerPhase:
    try:
        return ContainerPhase(status_code or "")
    except ValueError:
        # An unknown value is treated as still in progress: polling ends at the timeout.
        return ContainerPhase.IN_PROGRESS


def error_subcode(status: str | None) -> int | None:
    # Only the start is read: the subcode comes first ("Error: 2207026") and the text is Meta's.
    found = None if status is None else _SUBCODE.search(status[:_STATUS_SCAN_CHARS])
    return None if found is None else int(found.group(1))


class _Created(GraphModel):
    id: str = Field(pattern=GRAPH_ID)


class _Container(GraphModel):
    status_code: str | None = None
    # Not length-limited: a long explanation must not make a finished container unreadable.
    status: str | None = None


class _QuotaConfig(GraphModel):
    quota_total: int = Field(ge=0)
    quota_duration: int = Field(ge=0)


class _Quota(GraphModel):
    quota_usage: int = Field(ge=0)
    config: _QuotaConfig


class _QuotaBody(GraphModel):
    data: list[_Quota] = Field(min_length=1, max_length=10)


class _Owner(GraphModel):
    id: str = Field(pattern=GRAPH_ID)


class _MediaBody(GraphModel):
    id: str = Field(pattern=GRAPH_ID)
    permalink: str | None = Field(default=None, max_length=2048)
    owner: _Owner | None = None


class HttpInstagramPublisher:
    """The live adapter, on the same Graph rules (token header, appsecret_proof) as Facebook."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        graph_base_url: str,
        version: str,
        app_secret: SecretStr,
    ) -> None:
        self._graph = GraphCaller(
            http, graph_base_url=graph_base_url, version=version, app_secret=app_secret
        )

    @property
    def simulated(self) -> bool:
        return False

    async def create_container(
        self,
        ig_user_id: str,
        token: SecretStr,
        kind: ContainerKind,
        media_url: str,
        caption: str | None,
    ) -> str:
        url_field = "video_url" if kind in VIDEO_KINDS else "image_url"
        data = {**_CONTAINER_FIELDS[kind], url_field: media_url}
        if caption and kind in CAPTIONED_KINDS:
            data["caption"] = caption
        # Publishes nothing: a lost answer leaves at most an unused container that expires.
        body, trace = await self._graph.call(
            "POST",
            f"{self._graph.base}/{ig_user_id}/media",
            token,
            creates=False,
            data=data,
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
        )
        return parse_body(_Created, body, trace).id

    async def create_carousel(
        self,
        ig_user_id: str,
        token: SecretStr,
        children: Sequence[str],
        caption: str | None,
    ) -> str:
        """The CAROUSEL container over item containers already made, in their order."""
        data = {"media_type": "CAROUSEL", "children": ",".join(children)}
        if caption:
            data["caption"] = caption
        # Publishes nothing either: only media_publish can.
        body, trace = await self._graph.call(
            "POST",
            f"{self._graph.base}/{ig_user_id}/media",
            token,
            creates=False,
            data=data,
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
        )
        return parse_body(_Created, body, trace).id

    async def container_status(self, container_id: str, token: SecretStr) -> ContainerStatus:
        body, trace = await self._graph.call(
            "GET",
            f"{self._graph.base}/{container_id}",
            token,
            creates=False,
            params={"fields": "status_code,status"},
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
        )
        container = parse_body(_Container, body, trace)
        phase = container_phase(container.status_code)
        subcode = error_subcode(container.status) if phase is ContainerPhase.ERROR else None
        return ContainerStatus(phase=phase, error_subcode=subcode, trace_id=trace)

    async def publishing_quota(self, ig_user_id: str, token: SecretStr) -> PublishingQuota:
        body, trace = await self._graph.call(
            "GET",
            f"{self._graph.base}/{ig_user_id}/content_publishing_limit",
            token,
            creates=False,
            params={"fields": "quota_usage,config"},
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
        )
        quota = parse_body(_QuotaBody, body, trace).data[0]
        return PublishingQuota(
            used=quota.quota_usage,
            total=quota.config.quota_total,
            window_seconds=quota.config.quota_duration,
            trace_id=trace,
        )

    async def publish_container(
        self, ig_user_id: str, token: SecretStr, container_id: str
    ) -> PublishReceipt:
        body, trace = await self._graph.call(
            "POST",
            f"{self._graph.base}/{ig_user_id}/media_publish",
            token,
            creates=True,
            data={"creation_id": container_id},
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
            ambiguous_codes=_PUBLISH_AMBIGUOUS,
        )
        return PublishReceipt(media_id=parse_accepted(_Created, body, trace).id, trace_id=trace)

    async def media_status(self, ig_user_id: str, media_id: str, token: SecretStr) -> PostStatus:
        """An IG media object exists only once published; it must belong to this account."""
        body, trace = await self._graph.call(
            "GET",
            f"{self._graph.base}/{media_id}",
            token,
            creates=False,
            params={"fields": "id,permalink,owner"},
            classifier=classify_instagram,
            messages=ERROR_MESSAGES,
        )
        media = parse_body(_MediaBody, body, trace)
        if media.owner is not None and media.owner.id != ig_user_id:
            raise MetaPublishError(
                FailureKind.REJECTED,
                "That Instagram media belongs to another account.",
                trace_id=trace,
            )
        return PostStatus(is_published=True, permalink_url=media.permalink, trace_id=trace)
