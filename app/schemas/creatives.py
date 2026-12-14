# Creative draft schemas.

from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.creatives import MAX_MEDIA_ITEMS
from app.models.enums import (
    BriefField,
    CallToAction,
    Channel,
    ImageAdjustment,
    Language,
    PostFormat,
    brief_spec,
)
from app.schemas.common import (
    ApiModel,
    AudienceText,
    CaptionText,
    DestinationUrl,
    HeadlineText,
    ImageText,
    PromptText,
    RequestModel,
    SiteName,
    VideoScriptText,
    VisualInstructionsText,
)
from app.schemas.validations import ValidationRunSummary

_SITE_HELP = "One of the study snapshot's sites, exactly; leave out when not tied to one site."
_LINK_HELP = "https only."
_VIDEO_ASSET_HELP = (
    "Video formats only: an uploaded video of the creative's study that passed inspection (an "
    "asset_id from GET /media) and meets the channel's limits for the format (type, duration, "
    "width:height). Refused on image formats (422, type not_on_format)."
)
_VIDEO_SCRIPT_HELP = (
    "Video formats only (media_kind video): what the video says and shows, in order. Refused "
    "on image formats (422, type not_on_format), as image_text is refused on video formats."
)


class CreativeCreate(RequestModel):
    study_id: UUID
    prompt: PromptText
    caption: CaptionText | None = None
    image_text: ImageText | None = Field(
        default=None, description="Leave out for an image without text. Image formats only."
    )
    video_script: VideoScriptText | None = Field(default=None, description=_VIDEO_SCRIPT_HELP)
    video_asset_id: UUID | None = Field(default=None, description=_VIDEO_ASSET_HELP)
    language: Language
    channel: Channel
    post_format: PostFormat
    headline: HeadlineText | None = None
    call_to_action: CallToAction | None = None
    destination_url: DestinationUrl | None = Field(default=None, description=_LINK_HELP)
    site: SiteName | None = Field(default=None, description=_SITE_HELP)
    audience: AudienceText | None = None
    visual_instructions: VisualInstructionsText | None = None

    @model_validator(mode="after")
    def _format_matches_channel(self) -> Self:
        if brief_spec(self.channel, self.post_format) is None:
            raise ValueError(
                f"post_format {self.post_format.value!r} is not offered on {self.channel.value!r}"
            )
        return self


class CreativeUpdate(RequestModel):
    """Fields to change. Omitted fields keep their value; send any field but current_prompt as
    null to clear it."""

    current_prompt: PromptText | None = None
    caption: CaptionText | None = None
    image_text: ImageText | None = None
    video_script: VideoScriptText | None = Field(default=None, description=_VIDEO_SCRIPT_HELP)
    video_asset_id: UUID | None = Field(default=None, description=_VIDEO_ASSET_HELP)
    headline: HeadlineText | None = None
    call_to_action: CallToAction | None = None
    destination_url: DestinationUrl | None = Field(default=None, description=_LINK_HELP)
    site: SiteName | None = Field(default=None, description=_SITE_HELP)
    audience: AudienceText | None = None
    visual_instructions: VisualInstructionsText | None = None

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field to change")
        if "current_prompt" in self.model_fields_set and self.current_prompt is None:
            raise ValueError("current_prompt cannot be null")
        return self


class BriefIssueCode(StrEnum):
    # A post with a link must fill every field in its format's link_fields.
    REQUIRED_WITH_LINK = "REQUIRED_WITH_LINK"


class BriefIssue(ApiModel):
    field: BriefField
    code: BriefIssueCode


class _BriefFields(ApiModel):
    headline: str | None = Field(description="Link headline under the image, not on it.")
    call_to_action: CallToAction | None
    destination_url: str | None
    site: str | None
    audience: str | None
    visual_instructions: str | None = Field(
        description="Stored with the brief; image generation uses the prompt and image text only."
    )


class CreativeRead(_BriefFields):
    id: UUID
    study_id: UUID
    version: int = Field(
        description="The version shown: the current one, or the creative_version asked for."
    )
    current_version: int = Field(
        description='The newest version. Send as If-Match: "<current_version>" when editing; '
        "it equals version unless an older version was asked for."
    )
    original_prompt: str = Field(description="The first prompt, kept unchanged across versions.")
    current_prompt: str
    caption: str | None
    image_text: str | None = Field(description="Null when the image has no text.")
    video_script: str | None = Field(description="Video formats: the script; null when none.")
    video_asset_id: UUID | None = Field(
        description="Video formats: the uploaded video of this version; null until one is chosen."
    )
    language: Language
    channel: Channel
    post_format: PostFormat
    study_snapshot_id: UUID
    study_snapshot_version: int
    asset_id: UUID | None = Field(
        default=None,
        description="Newest image of the version shown: generated, or an upload attached with "
        "POST /creatives/{id}/media (the Instagram-ready copy). Null until one is stored and "
        "again after an edit creates a new version.",
    )
    created_by: str
    created_at: datetime
    updated_at: datetime
    validation_runs: list[ValidationRunSummary] = Field(
        default_factory=list,
        description="The newest stored run of each check (brief, text, image, image_text) of the "
        "version shown, in that order; a check that has not run, or is still queued, is left "
        "out. Same is_current as GET /validations/{validation_run_id}.",
    )
    brief_issues: list[BriefIssue] = Field(
        default_factory=list,
        description="What the version shown still needs before it can be approved. Saving "
        "works regardless; empty when the brief is complete.",
    )


class CreativeVersionRead(_BriefFields):
    version: int
    current_prompt: str
    caption: str | None
    image_text: str | None
    video_script: str | None = Field(description="Video formats: the script; null when none.")
    video_asset_id: UUID | None = Field(
        description="Video formats: the uploaded video of this version; null until one is chosen."
    )
    study_snapshot_id: UUID
    language: Language
    channel: Channel
    post_format: PostFormat
    asset_id: UUID | None = Field(
        description="Newest image generated for this version (what asset_id on the creative "
        "showed while it was current); null when none was. An edit starts a version without one."
    )
    created_by: str
    created_by_name: str | None = Field(
        description="The author's display name in this tenant; null when none is set, then show "
        "created_by (as approvals and the media library do)."
    )
    created_at: datetime


class CreativeVersionPage(ApiModel):
    items: list[CreativeVersionRead]
    next_cursor: int | None = Field(description="Pass as cursor for the next (older) page.")


class MediaAttach(RequestModel):
    asset_id: UUID = Field(
        description="An uploaded image of the creative's study that passed inspection (an "
        "asset_id from GET /media)."
    )


class AttachedMedia(ApiModel):
    """The Instagram-ready copy of an upload, now the version's image.

    This copy is what image validation checks, what the reviewer approves and what is posted,
    byte for byte. The upload itself is unchanged.
    """

    creative_id: UUID
    creative_version: int
    asset_id: UUID = Field(description="The copy: GET /assets/{asset_id} serves it.")
    source_asset_id: UUID = Field(description="The upload it was made from.")
    mime_type: str = Field(description="Always image/jpeg (baseline, one frame, sRGB).")
    width_px: int
    height_px: int
    size_bytes: int
    checksum_sha256: str
    source_mime_type: str
    source_width_px: int
    source_height_px: int
    jpeg_quality: int = Field(description="90 unless it was lowered to fit 8 MB.")
    adjustments: list[ImageAdjustment] = Field(
        description="What changed besides the re-encode, e.g. padded (white bars to reach 4:5 "
        "or 1.91:1; nothing is cropped), downscaled, converted_to_srgb, first_frame_only."
    )


class MediaItemsSet(RequestModel):
    """The images of a carousel or multi-photo post, in the order they are shown (NRC-32)."""

    asset_ids: list[UUID] = Field(
        min_length=2,
        max_length=MAX_MEDIA_ITEMS,
        description="2 or more images, no repeats; the version's network sets the maximum "
        "(Instagram and Facebook 10, GET /channel-accounts/{id}/capabilities: multi_image "
        "max_items). Each is an image of this version (generated for it, or an upload's "
        "Instagram copy attached to it) or, on Facebook, an uploaded image of the study.",
    )

    @model_validator(mode="after")
    def _no_repeats(self) -> Self:
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise ValueError("asset_ids must not repeat an image")
        return self


class MediaItemsRead(ApiModel):
    """A version's image list now. Approvals bind it: any change makes them stale."""

    creative_id: UUID
    creative_version: int
    revision: int = Field(
        description="How many times the list was set for this version; 0 when it never was "
        "(a single-image post, asset_ids empty)."
    )
    asset_ids: list[UUID] = Field(description="In the order they are shown.")
    set_by: str | None = Field(description="Who set this list; null when it never was.")
    set_at: datetime | None
