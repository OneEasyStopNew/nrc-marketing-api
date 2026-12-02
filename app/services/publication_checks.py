"""Checks a publication must pass when it is scheduled and again right before it is sent.

They read the source tables, never the publication's own copy, so an edit, a study closure, a
new policy or an expired media authorization after scheduling blocks unsent content. The
approval guard (NRC-12) and the publish gate (NRC-31) run next to these; this module covers what
neither owns and keeps the publication safe on its own while NRC-12 is not wired.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationNotPassedError
from app.models import Asset, Creative, CreativeVersion, MediaUpload, StudySnapshot
from app.models.enums import Channel, IdentifiablePerson, RecruitmentStatus
from app.schemas.assets import AssetOrigin
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.uploads import AuthorizationStatus
from app.services.channel_capabilities import capability_record, format_rule
from app.services.eligibility import assert_generation_allowed
from app.services.uploads import authorization_status


class BlockReason(StrEnum):
    """Why a publication is BLOCKED (state_code). The UI branches on these values; NRC-31's
    DispatchBlock values (ROLE_NOT_ALLOWED, ACCOUNT_NOT_IN_SET, ...) appear here too."""

    # Fail closed: the build has no approval guard (NRC-12; wired since NRC-49).
    APPROVAL_GUARD_UNAVAILABLE = "APPROVAL_GUARD_UNAVAILABLE"
    APPROVAL_NOT_FOUND = "APPROVAL_NOT_FOUND"
    # The guard's own refusal code (stale approval); details.stale_reasons says why.
    APPROVAL_NOT_FRESH = "APPROVAL_NOT_FRESH"
    # The approval covers another version, manifest or asset than this publication.
    APPROVAL_MISMATCH = "APPROVAL_MISMATCH"
    # The guard's placement refusals: the approval or the publication names no channel account,
    # or the approval covers another account or destination (details.fields).
    APPROVAL_PLACEMENT_MISSING = "APPROVAL_PLACEMENT_MISSING"
    APPROVAL_PLACEMENT_MISMATCH = "APPROVAL_PLACEMENT_MISMATCH"
    CREATIVE_EDITED = "CREATIVE_EDITED"
    STUDY_CLOSED = "STUDY_CLOSED"
    # The brief has no PASS against the active policy version (new rules, or never validated).
    VALIDATION_NOT_CURRENT = "VALIDATION_NOT_CURRENT"
    CAPTION_MISSING = "CAPTION_MISSING"
    MEDIA_NOT_FOUND = "MEDIA_NOT_FOUND"
    MEDIA_TYPE_MISMATCH = "MEDIA_TYPE_MISMATCH"
    MEDIA_TOO_LARGE = "MEDIA_TOO_LARGE"
    MEDIA_NOT_FOR_VERSION = "MEDIA_NOT_FOR_VERSION"
    MEDIA_NOT_AUTHORIZED = "MEDIA_NOT_AUTHORIZED"
    MEDIA_AUTHORIZATION_EXPIRED = "MEDIA_AUTHORIZATION_EXPIRED"
    CHANNEL_NOT_SUPPORTED = "CHANNEL_NOT_SUPPORTED"
    PUBLISHING_DISABLED = "PUBLISHING_DISABLED"
    MEDIA_STORAGE_UNAVAILABLE = "MEDIA_STORAGE_UNAVAILABLE"
    ACCOUNT_TOKEN_MISSING = "ACCOUNT_TOKEN_MISSING"  # noqa: S105  reason code, not a credential
    ACCOUNT_TOKEN_INVALID = "ACCOUNT_TOKEN_INVALID"  # noqa: S105  reason code, not a credential
    ACCOUNT_PERMISSION_MISSING = "ACCOUNT_PERMISSION_MISSING"
    # Dispatch came later than PUBLICATION_MISSED_WINDOW_SECONDS after the due time.
    SCHEDULE_MISSED = "SCHEDULE_MISSED"


MESSAGES: Final = {
    BlockReason.APPROVAL_GUARD_UNAVAILABLE: "Approval checks are not connected yet, so nothing "
    "is sent. Retry once approvals are live.",
    BlockReason.APPROVAL_NOT_FOUND: "The approval does not exist in this tenant.",
    BlockReason.APPROVAL_NOT_FRESH: "The approval no longer covers the creative as it is now. "
    "Get a new approval.",
    BlockReason.APPROVAL_MISMATCH: "The approval is for another version, manifest or asset.",
    BlockReason.APPROVAL_PLACEMENT_MISSING: "The approval does not name the account this post "
    "goes to. Get an approval for this account.",
    BlockReason.APPROVAL_PLACEMENT_MISMATCH: "The approval covers a different account or "
    "destination. Get an approval for this account.",
    BlockReason.CREATIVE_EDITED: "The creative was edited after this version was approved.",
    BlockReason.STUDY_CLOSED: "The study is closed to recruitment.",
    BlockReason.VALIDATION_NOT_CURRENT: "The brief has not passed validation against the active "
    "policy (the rules may have changed).",
    BlockReason.CAPTION_MISSING: "A text post needs a caption on the approved version.",
    BlockReason.MEDIA_NOT_FOUND: "The media file is not in this tenant's library.",
    BlockReason.MEDIA_TYPE_MISMATCH: "The media file is not the type this post needs.",
    BlockReason.MEDIA_TOO_LARGE: "The media file is larger than Facebook accepts for this post.",
    BlockReason.MEDIA_NOT_FOR_VERSION: "The media file belongs to another creative or version.",
    BlockReason.MEDIA_NOT_AUTHORIZED: "The media file has no usage authorization for Facebook.",
    BlockReason.MEDIA_AUTHORIZATION_EXPIRED: "The media file's usage authorization has expired.",
    BlockReason.CHANNEL_NOT_SUPPORTED: "Publishing to this channel is not built yet.",
    BlockReason.PUBLISHING_DISABLED: "Publishing is switched off in this environment.",
    BlockReason.MEDIA_STORAGE_UNAVAILABLE: "Media storage is not configured for the worker.",
    BlockReason.ACCOUNT_TOKEN_MISSING: "The account has no usable Meta access. Reconnect it.",
    BlockReason.ACCOUNT_TOKEN_INVALID: "Meta no longer accepts the account's access. Check or "
    "reconnect the account.",
    BlockReason.ACCOUNT_PERMISSION_MISSING: "Meta refused a permission for this Page. Reconnect "
    "the account with the publishing permissions.",
    BlockReason.SCHEDULE_MISSED: "The post was not sent near its scheduled time (worker outage, "
    "pause or restore). Retry it to send it now.",
}
_USABLE_AUTHORIZATION: Final = frozenset(
    {AuthorizationStatus.NO_PERSON_DECLARED, AuthorizationStatus.RECORDED}
)


class PublicationBlockedError(Exception):
    """A check refused the publication. reason is a BlockReason (or a DispatchBlock) value."""

    def __init__(self, reason: str, message: str, details: dict[str, object] | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.details = details or {}


def blocked(reason: BlockReason, **details: object) -> PublicationBlockedError:
    return PublicationBlockedError(reason.value, MESSAGES[reason], details)


@dataclass(frozen=True, slots=True)
class ContentTarget:
    tenant_id: UUID
    creative_id: UUID
    creative_version: int
    content_type: ContentType
    asset_id: UUID | None


@dataclass(frozen=True, slots=True)
class MediaObject:
    # Where the approved file is; the worker signs a short-lived URL for Meta from it.
    bucket: str
    key: str
    version_id: str | None
    mime_type: str


@dataclass(frozen=True, slots=True)
class PublishContent:
    study_id: UUID
    caption: str | None
    media: MediaObject | None


async def check_content(db: AsyncSession, target: ContentTarget, now: datetime) -> PublishContent:
    """Re-read the creative, study, validation and media this publication depends on.

    Raises:
        PublicationBlockedError: the first check that fails.
    """
    row = (
        await db.execute(
            select(Creative.current_version, Creative.study_id, CreativeVersion.caption)
            .join(
                CreativeVersion,
                (CreativeVersion.creative_id == Creative.id)
                & (CreativeVersion.version == target.creative_version),
            )
            .where(Creative.tenant_id == target.tenant_id, Creative.id == target.creative_id)
        )
    ).one_or_none()
    if row is None or row.current_version != target.creative_version:
        raise blocked(
            BlockReason.CREATIVE_EDITED,
            current_version=None if row is None else row.current_version,
        )
    status = await db.scalar(
        select(StudySnapshot.recruitment_status)
        .where(StudySnapshot.tenant_id == target.tenant_id, StudySnapshot.study_id == row.study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    if status is not RecruitmentStatus.RECRUITING:
        raise blocked(BlockReason.STUDY_CLOSED)
    try:
        await assert_generation_allowed(
            db, target.tenant_id, target.creative_id, target.creative_version
        )
    except ValidationNotPassedError as error:
        raise blocked(
            BlockReason.VALIDATION_NOT_CURRENT, status=(error.details or {}).get("status")
        ) from None
    if target.content_type is ContentType.TEXT:
        if not (row.caption or "").strip():
            raise blocked(BlockReason.CAPTION_MISSING)
        return PublishContent(study_id=row.study_id, caption=row.caption, media=None)
    media = await _check_media(db, target, row.study_id, now)
    return PublishContent(study_id=row.study_id, caption=row.caption, media=media)


async def _check_media(
    db: AsyncSession, target: ContentTarget, study_id: UUID, now: datetime
) -> MediaObject:
    found = (
        await db.execute(
            select(Asset, MediaUpload)
            .outerjoin(
                MediaUpload,
                (MediaUpload.tenant_id == Asset.tenant_id) & (MediaUpload.id == Asset.upload_id),
            )
            .where(Asset.tenant_id == target.tenant_id, Asset.id == target.asset_id)
        )
    ).one_or_none()
    if found is None:
        raise blocked(BlockReason.MEDIA_NOT_FOUND)
    asset, upload = found
    # Type and size come from the Facebook record in NRC-31's registry, the one source of truth.
    record = capability_record(Network.FACEBOOK.value)
    rule = None if record is None else format_rule(record, target.content_type)
    if rule is None or asset.mime_type not in rule.mime_types:
        raise blocked(BlockReason.MEDIA_TYPE_MISMATCH, mime_type=asset.mime_type)
    if rule.max_bytes is not None and asset.size_bytes > rule.max_bytes:
        raise blocked(BlockReason.MEDIA_TOO_LARGE, max_bytes=rule.max_bytes)
    if asset.origin == AssetOrigin.GENERATED.value:
        if (asset.creative_id, asset.creative_version) != (
            target.creative_id,
            target.creative_version,
        ):
            raise blocked(BlockReason.MEDIA_NOT_FOR_VERSION)
    elif upload is None or asset.study_id != study_id:
        raise blocked(BlockReason.MEDIA_NOT_FOR_VERSION)
    else:
        _check_authorization(upload, now)
    return MediaObject(
        bucket=asset.bucket,
        key=asset.s3_key,
        version_id=asset.s3_version_id,
        mime_type=asset.mime_type,
    )


def _check_authorization(upload: MediaUpload, now: datetime) -> None:
    status = authorization_status(
        upload.identifiable_person,
        upload.usage_authorization_ref,
        upload.authorization_expires_at,
        now,
    )
    if status is AuthorizationStatus.EXPIRED:
        raise blocked(BlockReason.MEDIA_AUTHORIZATION_EXPIRED)
    if status not in _USABLE_AUTHORIZATION:
        raise blocked(BlockReason.MEDIA_NOT_AUTHORIZED, status=status.value)
    covers_facebook = Channel.FACEBOOK.value in upload.permitted_channels
    if upload.identifiable_person is not IdentifiablePerson.NO and not covers_facebook:
        raise blocked(BlockReason.MEDIA_NOT_AUTHORIZED, status=status.value)
