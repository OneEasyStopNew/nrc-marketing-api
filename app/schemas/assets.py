# Asset and draft-export contract (implemented in D3 and D5).

import unicodedata
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field

from app.models.assets import ARCHIVE_REASON_MAX_CHARS
from app.models.enums import Channel, Language, MediaKind, PostFormat
from app.schemas.common import ApiModel, RequestModel
from app.schemas.uploads import MediaAuthorization, VideoInfo
from app.schemas.validations import CoverageGap, ValidationRunSummary


class AssetOrigin(StrEnum):
    GENERATED = "generated"
    UPLOADED = "uploaded"
    # An upload re-encoded for one Instagram creative version (NRC-15); never listed in the
    # media library, which shows the upload itself.
    CONVERTED = "converted"


_UPLOAD_ONLY = "Set for uploads and their Instagram copies; null for generated images."
_VIDEO_ONLY = "Set for videos; null for images."


_JOINERS = frozenset({"‌", "‍"})


def _archive_reason(value: str) -> str:
    # Shown with the asset to anyone who can read it; never logged.
    value = unicodedata.normalize("NFC", value).strip()
    if not value:
        raise ValueError("must not be blank")
    # Checked after normalizing: NFC can lengthen a string past the column size.
    if len(value) > ARCHIVE_REASON_MAX_CHARS:
        raise ValueError(f"must be at most {ARCHIVE_REASON_MAX_CHARS} characters")
    # Format characters (right-to-left overrides and the like) can disguise text, but the joiners
    # are part of emoji sequences and of scripts such as Persian, so they are allowed.
    if any(unicodedata.category(char) in ("Cc", "Cf") and char not in _JOINERS for char in value):
        raise ValueError("must not contain control characters")
    return value


ArchiveReason = Annotated[str, Field(min_length=1), AfterValidator(_archive_reason)]


class ArchiveRequest(RequestModel):
    reason: ArchiveReason | None = Field(
        default=None,
        description=f"Why the file is removed, at most {ARCHIVE_REASON_MAX_CHARS} characters. "
        "Ignored when the file is already archived.",
    )


class AssetArchive(ApiModel):
    """The file was removed from the library: hidden from GET /media.

    Image validation and attachments will refuse it (ASSET_ARCHIVED) once they use library files.

    Its bytes and record are kept, so existing records that point at it keep working.
    """

    archived_at: datetime
    archived_by: str
    reason: str | None


_ARCHIVED = "Set while the file is removed from the library (archived); null otherwise."


class ArchiveState(ApiModel):
    asset_id: UUID
    archived: AssetArchive | None = Field(description=_ARCHIVED)


class AssetRead(ApiModel):
    """Immutable stored bytes: any change produces a new asset_id and needs new validation.

    Uploads appear here only once they passed inspection (READY).
    """

    asset_id: UUID
    creative_id: UUID | None = Field(description="Null for an upload not tied to a draft.")
    origin: AssetOrigin
    study_id: UUID | None = Field(default=None, description=_UPLOAD_ONLY)
    name: str | None = Field(default=None, description=_UPLOAD_ONLY)
    authorization: MediaAuthorization | None = Field(default=None, description=_UPLOAD_ONLY)
    mime_type: str
    kind: MediaKind = Field(default=MediaKind.IMAGE, description="From the stored type.")
    width_px: int
    height_px: int
    video: VideoInfo | None = Field(default=None, description=_VIDEO_ONLY)
    size_bytes: int
    checksum_sha256: str
    provider: str | None
    model: str | None
    created_at: datetime
    download_url: str | None = Field(description="Short-lived; do not store or log it.")
    download_url_expires_at: datetime | None
    archived: AssetArchive | None = Field(default=None, description=_ARCHIVED)


class MediaItem(ApiModel):
    """A finished generated image, or an upload that passed inspection, the caller can see."""

    asset_id: UUID
    creative_id: UUID | None = Field(description="Null for an upload not tied to a draft.")
    creative_version: int | None = Field(description="Null for uploads.")
    origin: AssetOrigin
    study_id: UUID | None = Field(default=None, description=_UPLOAD_ONLY)
    name: str | None = Field(default=None, description=_UPLOAD_ONLY)
    authorization: MediaAuthorization | None = Field(default=None, description=_UPLOAD_ONLY)
    mime_type: str
    kind: MediaKind = Field(default=MediaKind.IMAGE, description="From the stored type.")
    width_px: int
    height_px: int
    video: VideoInfo | None = Field(default=None, description=_VIDEO_ONLY)
    size_bytes: int
    created_at: datetime
    created_by: str
    created_by_name: str | None = Field(
        description="Display name of whoever generated or uploaded it; null when none is set."
    )
    download_url: str | None = Field(description="Short-lived; do not store or log it.")
    download_url_expires_at: datetime | None
    archived: AssetArchive | None = Field(
        default=None, description=_ARCHIVED + " Listed only with include_archived=true."
    )


class MediaPage(ApiModel):
    items: list[MediaItem]
    next_cursor: datetime | None = Field(description="Pass as cursor for the next (older) page.")


class ExportCheck(ValidationRunSummary):
    """The newest stored run of one check of the exported version, as it ended.

    A FAIL or NEEDS_REVIEW outcome, an unfinished run and every coverage gap are exported as they
    are: a draft with open findings is still a draft, never an approval.
    """

    coverage_gaps: list[CoverageGap] = Field(
        description="What the run could not assess; any gap on a mandatory rule blocks a PASS."
    )
    policy_bundle_version: int | None = Field(
        description="The policy bundle this run was checked against, kept as stored: it does not "
        "change when another bundle is activated later."
    )
    checked_exported_image: bool | None = Field(
        default=None,
        description="Image runs only: whether the run checked the image exported here. False "
        "when a newer image was generated for the version after the check; read the outcome as "
        "belonging to another image. Null for text checks.",
    )


class ExportManifest(ApiModel):
    """A review draft. It carries no approval and causes no publication."""

    status: Literal["DRAFT"]
    creative_id: UUID
    creative_version: int
    caption: str | None
    image: AssetRead = Field(
        description="The newest image of the version: generated (origin GENERATED) or an upload "
        "attached with POST /creatives/{id}/media (origin CONVERTED)."
    )
    study_snapshot_version: int
    policy_bundle_version: int | None = Field(
        description="The one policy bundle every check in `checks` ran under, as stored. Null "
        "when no check ran or the checks used different bundles: read `checks[].policy_bundle_"
        "version`. Not the active bundle; see active_policy_bundle_version."
    )
    active_policy_bundle_version: int | None = Field(
        default=None,
        description="The bundle active when the draft was exported (null: none active). Compare "
        "with the checks' bundles to see that the policy has changed since they ran.",
    )
    latest_validation: ValidationRunSummary | None
    exported_at: datetime
    image_text: str | None = Field(default=None, description="Text rendered in the image.")
    language: Language | None = None
    channel: Channel | None = None
    post_format: PostFormat | None = None
    checks: list[ExportCheck] = Field(
        default_factory=list,
        description="The newest stored run of each check (brief, text, image, image_text) of "
        "this version, in that order, with outcome and coverage gaps. A check that has not run "
        "is left out. Read outcome and is_current before relying on the draft.",
    )
