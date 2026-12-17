# Publishing approved creatives to channel accounts (NRC-14, NRC-15, NRC-32).

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, NaiveDatetime, StringConstraints, model_validator

from app.models.channel_accounts import AccountChannel
from app.models.enums import CreativeKind
from app.models.publications import (
    GRAPH_ID_PATTERN,
    MAX_PUBLICATION_ITEMS,
    PAUSE_REASON_MAX_CHARS,
    PROVIDER_ID_MAX_CHARS,
    RESOLUTION_NOTE_MAX_CHARS,
    PublicationState,
)
from app.schemas.channel_capabilities import ContentType
from app.schemas.common import ApiModel, RequestModel

# IANA names: Area/Location[/Sub], or a bare name such as UTC. Checked against tzdata later.
TIME_ZONE_PATTERN = r"^[A-Za-z][A-Za-z0-9_+-]{0,30}(/[A-Za-z0-9_+-]{1,30}){0,2}$"


class PublicationContentType(StrEnum):
    """What this app can publish now (values of NRC-31's ContentType). Which ones a given account
    takes is in its capabilities: Facebook Pages text, image, video, short video, multi-photo
    posts and Page Stories; Instagram image, video (a Reel shared to the feed), short video (a
    Reel), carousels and Stories."""

    TEXT = ContentType.TEXT.value
    IMAGE = ContentType.IMAGE.value
    # Instagram carousel or Facebook multi-photo post: asset_ids in the approved order.
    MULTI_IMAGE = ContentType.MULTI_IMAGE.value
    # A feed video (post format feed_video): a 1:1, 4:5 or 16:9 uploaded video.
    VIDEO = ContentType.VIDEO.value
    SHORT_VIDEO = ContentType.SHORT_VIDEO.value
    STORY = ContentType.STORY.value


class ReconcileResolution(StrEnum):
    # Look the recorded provider ids up again (needs an id).
    LOOKUP = "lookup"
    # A person found the post on the Page or Instagram account: give its id (Facebook post id or
    # Instagram media id); it is verified with Meta before use.
    CONFIRMED_PUBLISHED = "confirmed_published"
    # A person checked the Page and the post is not there: ends the attempt as FAILED.
    CONFIRMED_NOT_PUBLISHED = "confirmed_not_published"


TimeZoneName = Annotated[
    str,
    Field(
        max_length=64,
        pattern=TIME_ZONE_PATTERN,
        description="IANA time zone, e.g. America/New_York.",
        examples=["America/New_York"],
    ),
]
ManifestHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", examples=["4c1f" + "0" * 60])]
GraphId = Annotated[str, Field(max_length=PROVIDER_ID_MAX_CHARS, pattern=GRAPH_ID_PATTERN)]
NoteText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=10, max_length=RESOLUTION_NOTE_MAX_CHARS),
]


class ScheduleInput(RequestModel):
    """Publish now, or at a wall-clock time in a time zone (never both).

    The local time is kept as given; the UTC dispatch time is resolved from it. A time that does
    not exist or happens twice around a DST change is refused with 422 SCHEDULE_TIME_INVALID.
    """

    publish_now: bool
    scheduled_local_time: NaiveDatetime | None = Field(
        default=None,
        description="Wall-clock time without offset, e.g. 2026-12-10T09:30:00.",
        examples=["2026-12-10T09:30:00"],
    )
    timezone: TimeZoneName | None = None

    @model_validator(mode="after")
    def _one_mode(self) -> Self:
        scheduled = self.scheduled_local_time is not None or self.timezone is not None
        if self.publish_now and scheduled:
            raise ValueError("send either publish_now=true or scheduled_local_time and timezone")
        if not self.publish_now and (self.scheduled_local_time is None or self.timezone is None):
            raise ValueError("a scheduled post needs scheduled_local_time and timezone")
        return self


class PublicationRequest(ScheduleInput):
    # What one publication and a batch (NRC-68) share: everything but the account field.

    creative_id: UUID
    creative_version: int = Field(ge=1)
    approval_id: UUID = Field(description="The NRC-12 approval of this exact version.")
    approval_manifest_hash: ManifestHash = Field(
        description="manifest_sha256 of that approval; dispatch refuses any other."
    )
    content_type: PublicationContentType | None = Field(
        default=None,
        description="Must be a placement the approval covers: a story_image approval publishes "
        "as story only, a feed_image approval never as story (409 PUBLICATION_NOT_ALLOWED, "
        "details.reason CONTENT_TYPE_NOT_APPROVED). Left out, it is the approved post format's: "
        "image for feed_image, story for story_image, short_video for short_video, video for "
        "feed_video, text for text.",
    )
    asset_id: UUID | None = Field(
        default=None,
        description="The approved image or video of an image, video, short_video or story post.",
    )
    asset_ids: list[UUID] | None = Field(
        default=None,
        min_length=2,
        max_length=MAX_PUBLICATION_ITEMS,
        description="multi_image only: the approved media in the order they are shown. The "
        "account's network sets how many it takes (capabilities: min_items, max_items).",
    )

    @model_validator(mode="after")
    def _media_matches_content(self) -> Self:
        kind = self.content_type
        if kind is PublicationContentType.MULTI_IMAGE:
            if self.asset_id is not None or self.asset_ids is None:
                raise ValueError("a multi_image post takes asset_ids, not asset_id")
            if len(set(self.asset_ids)) != len(self.asset_ids):
                raise ValueError("asset_ids must not repeat an asset")
            return self
        if self.asset_ids is not None:
            raise ValueError("asset_ids goes with multi_image only")
        if kind is None:
            # Derived from the approved post format at scheduling: image or story with asset_id,
            # text without; the approval guard refuses media that differ from the approved ones.
            return self
        text_only = kind is PublicationContentType.TEXT
        if text_only and self.asset_id is not None:
            raise ValueError("a text post takes no asset_id")
        if not text_only and self.asset_id is None:
            raise ValueError(f"a {kind.value} post needs asset_id")
        return self

    @property
    def media_ids(self) -> tuple[UUID, ...]:
        # Every media item in order: asset_ids, the single asset_id, or none for text.
        if self.asset_ids is not None:
            return tuple(self.asset_ids)
        return () if self.asset_id is None else (self.asset_id,)


class PublicationCreate(PublicationRequest):
    channel_account_id: UUID
    # A batch (NRC-68) is for generated creatives only, so only a single publication takes it.
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE,
        description="client_creative: creative_id is a validation-only creative "
        "(/client-creatives, NRC-40) approved with creative_kind client_creative.",
    )


class PublicationReschedule(ScheduleInput):
    pass


class PublicationReconcile(RequestModel):
    resolution: ReconcileResolution
    provider_post_id: GraphId | None = Field(
        default=None, description="Only with confirmed_published: the post id found on the Page."
    )
    note: NoteText | None = Field(
        default=None, description="Required when a person confirms an outcome: what they checked."
    )

    @model_validator(mode="after")
    def _fields_match_resolution(self) -> Self:
        confirmed = self.resolution is not ReconcileResolution.LOOKUP
        if confirmed and self.note is None:
            raise ValueError("a confirmed resolution needs a note")
        published = self.resolution is ReconcileResolution.CONFIRMED_PUBLISHED
        if published != (self.provider_post_id is not None):
            raise ValueError("provider_post_id goes with confirmed_published only")
        return self


class PublishingPauseCreate(RequestModel):
    reason: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=3, max_length=PAUSE_REASON_MAX_CHARS),
    ]


class PublicationAttemptRead(ApiModel):
    attempt_id: UUID
    number: int
    state: PublicationState
    trigger: str = Field(description="create or retry.")
    due_at: datetime
    validating_at: datetime | None
    submitted_at: datetime | None
    finished_at: datetime | None
    due_to_submit_ms: int | None = Field(description="Delay from due time to the provider call.")
    provider_post_id: str | None = Field(
        description="Facebook post id, or the Instagram media id once Instagram published it."
    )
    provider_media_id: str | None = Field(description="Facebook photo or video id.")
    provider_container_id: str | None = Field(
        description="Instagram media container (the carousel container for a carousel), "
        "recorded before it is polled or published."
    )
    provider_child_ids: list[str] = Field(
        description="Provider id of each media item, in item order: Instagram carousel item "
        "containers or Facebook unpublished photos. Empty for single-media posts."
    )
    publish_requested_at: datetime | None = Field(
        description="When the call that can make the post visible was sent (Instagram "
        "media_publish, Facebook multi-photo feed post or Page Story). Set means the post may "
        "be live."
    )
    provider_trace_id: str | None = Field(description="Meta's x-fb-trace-id, for support.")
    simulated: bool = Field(
        description="Sent to the labelled simulator (PUBLISHING_MODE=simulator, the demo "
        "fallback), not to Facebook or Instagram."
    )
    failure_code: str | None
    failure_message: str | None
    outcome_source: str | None = Field(description="submit, lookup or operator.")
    resolved_by: str | None
    resolution_note: str | None
    created_at: datetime


class PublicationSummary(ApiModel):
    publication_id: UUID
    batch_id: UUID | None = Field(
        description="NRC-68: the batch it was created in (POST /publication-batches); null for "
        "a publication created on its own."
    )
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE, description="Which creative creative_id names."
    )
    creative_id: UUID
    creative_version: int
    approval_id: UUID
    approval_manifest_hash: str
    channel_account_id: UUID
    channel: AccountChannel
    content_type: ContentType
    asset_id: UUID | None = Field(description="The single media item, or the first of several.")
    asset_ids: list[UUID] = Field(
        description="Every media item in the approved order (one for a single image or video, "
        "none for text)."
    )
    state: PublicationState
    state_code: str | None = Field(description="Why it is BLOCKED, FAILED, UNKNOWN or waiting.")
    state_message: str | None
    version: int = Field(description="Send it as If-Match to reschedule, cancel or retry.")
    publish_now: bool
    scheduled_local_time: datetime | None = Field(description="As chosen, without offset.")
    timezone: str | None
    dispatch_at: datetime = Field(description="When it is due, UTC.")
    provider_post_id: str | None
    permalink_url: str | None = Field(
        description="Set only once Meta confirmed the post. An Instagram post confirmed only by "
        "its container status (lost publish answer) has none."
    )
    simulated: bool = Field(
        description="The last send went to the labelled simulator (PUBLISHING_MODE=simulator, "
        "the demo fallback): nothing was posted to Facebook or Instagram, and the post id and "
        "permalink are not real. A simulated PUBLISHED publication also has state_code SIMULATED."
    )
    published_at: datetime | None
    unknown_since: datetime | None
    created_by: str
    created_at: datetime
    updated_at: datetime
    cancelled_at: datetime | None


class PublicationRead(PublicationSummary):
    residual_risk: str | None = Field(
        description="When the post may already be live and cannot be withdrawn from here."
    )
    attempts: list[PublicationAttemptRead]


class PublicationPage(ApiModel):
    items: list[PublicationSummary]
    next_before: datetime | None = Field(description="Pass as before for the next (older) page.")


class PublishingControlsRead(ApiModel):
    publishing_mode: Literal["off", "simulator", "live"] = Field(
        description="Operator setting PUBLISHING_MODE. off: nothing is sent. simulator: the "
        "demo fallback, posts are SIMULATED and never reach Facebook or Instagram (show it on "
        "screen). live: the Graph API."
    )
    global_paused: bool = Field(description="Operator setting PUBLISHING_PAUSED (all tenants).")
    tenant_paused: bool
    reason: str | None
    changed_by: str | None
    changed_at: datetime | None
