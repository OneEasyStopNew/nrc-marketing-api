"""Checks a publication must pass when it is scheduled and again right before it is sent.

They read the source tables, never the publication's own copy, so an edit, a study closure, a
new policy or an expired media authorization after scheduling blocks unsent content. The
approval guard (NRC-12) and the publish gate (NRC-31) run next to these; this module covers what
neither owns.

A carousel or multi-photo post (NRC-32) is checked item by item, in the approved order, before
anything is sent: every item must pass the same lineage, authorization, type, size and shape
checks, and the item count must be within the network's limits. An Instagram carousel's items
must also share the first item's framing (width:height), since Instagram crops to it.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ValidationNotPassedError
from app.models import (
    Asset,
    ClientCreative,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    MediaUpload,
    StudySnapshot,
)
from app.models.enums import (
    TEXT_POST_FORMATS,
    VIDEO_POST_FORMATS,
    CreativeKind,
    IdentifiablePerson,
    MediaKind,
    PostFormat,
    RecruitmentStatus,
    media_kind,
)
from app.models.studies import missing_wording
from app.schemas.approvals import BlockerCode
from app.schemas.assets import AssetOrigin
from app.schemas.channel_capabilities import CapabilityRecord, ContentType, FormatRule, Network
from app.schemas.uploads import AuthorizationStatus
from app.services.approval_gate import StateLoader, report_gate
from app.services.approval_gate_client import client_version_state
from app.services.caption_limits import over_limit
from app.services.channel_capabilities import (
    capability_record,
    format_rule,
    instagram,
    parse_aspect_ratio,
)
from app.services.eligibility import assert_generation_allowed, assert_video_validated
from app.services.uploads import authorization_status
from app.services.validations import AssetPin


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
    # The content type is not the placement the approval covers: a feed approval sent as a
    # Story, or a Story approval sent as a feed post (details.post_format, NRC-32).
    CONTENT_TYPE_NOT_APPROVED = "CONTENT_TYPE_NOT_APPROVED"
    CREATIVE_EDITED = "CREATIVE_EDITED"
    STUDY_CLOSED = "STUDY_CLOSED"
    # No approved claims or required disclosures yet: an internal draft study (NRC-72);
    # details.missing says which.
    STUDY_NOT_READY = "STUDY_NOT_READY"
    # The brief has no PASS against the active policy version (new rules, or never validated).
    VALIDATION_NOT_CURRENT = "VALIDATION_NOT_CURRENT"
    # A video post (NRC-9) whose video has no PASS of exactly this file under the active policy;
    # details.status and details.validation_run_id as in VALIDATION_NOT_PASSED.
    VIDEO_NOT_VALIDATED = "VIDEO_NOT_VALIDATED"
    CAPTION_MISSING = "CAPTION_MISSING"
    # Over the network's caption limits (Instagram: 2,200 characters, 30 hashtags, 20 mentions).
    CAPTION_TOO_LONG = "CAPTION_TOO_LONG"
    CAPTION_TOO_MANY_HASHTAGS = "CAPTION_TOO_MANY_HASHTAGS"
    CAPTION_TOO_MANY_MENTIONS = "CAPTION_TOO_MANY_MENTIONS"
    MEDIA_NOT_FOUND = "MEDIA_NOT_FOUND"
    # A carousel or multi-photo post with fewer or more items than the network takes (NRC-32).
    MEDIA_ITEM_COUNT = "MEDIA_ITEM_COUNT"
    # An Instagram carousel item whose width:height differs from the first item's: Instagram
    # crops every item to the first one's ratio, which could cut off a disclosure (NRC-32).
    CAROUSEL_MIXED_FRAMING = "CAROUSEL_MIXED_FRAMING"
    MEDIA_TYPE_MISMATCH = "MEDIA_TYPE_MISMATCH"
    # An Instagram image that is not one this service encoded (a generated image, or an upload's
    # Instagram copy): only those are known to be single-frame baseline JPEGs.
    MEDIA_NOT_INSTAGRAM_READY = "MEDIA_NOT_INSTAGRAM_READY"
    MEDIA_TOO_LARGE = "MEDIA_TOO_LARGE"
    MEDIA_ASPECT_RATIO = "MEDIA_ASPECT_RATIO"
    MEDIA_NOT_FOR_VERSION = "MEDIA_NOT_FOR_VERSION"
    MEDIA_NOT_AUTHORIZED = "MEDIA_NOT_AUTHORIZED"
    MEDIA_AUTHORIZATION_EXPIRED = "MEDIA_AUTHORIZATION_EXPIRED"
    CHANNEL_NOT_SUPPORTED = "CHANNEL_NOT_SUPPORTED"
    # content_type "text" for a version with an image post format, or an image content type for
    # a text post (NRC-14). details: content_type, post_format.
    CONTENT_TYPE_MISMATCH = "CONTENT_TYPE_MISMATCH"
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
    BlockReason.CONTENT_TYPE_NOT_APPROVED: "The approval is for another post format (feed or "
    "Story). Publish it as the approved format, or get an approval for this one.",
    BlockReason.CREATIVE_EDITED: "The creative was edited after this version was approved.",
    BlockReason.STUDY_CLOSED: "The study is closed to recruitment.",
    BlockReason.STUDY_NOT_READY: "The study has no approved claims or required disclosures "
    "yet, so it is an internal draft and cannot be published.",
    BlockReason.VALIDATION_NOT_CURRENT: "The brief has not passed validation against the active "
    "policy (the rules may have changed).",
    BlockReason.VIDEO_NOT_VALIDATED: "The video has not passed video validation against the "
    "active policy. Validate the video and get it approved again.",
    BlockReason.CAPTION_MISSING: "A text post needs a caption on the approved version.",
    BlockReason.CAPTION_TOO_LONG: "The caption is longer than this network accepts.",
    BlockReason.CAPTION_TOO_MANY_HASHTAGS: "The caption has more hashtags than this network "
    "accepts.",
    BlockReason.CAPTION_TOO_MANY_MENTIONS: "The caption has more @mentions than this network "
    "accepts.",
    BlockReason.MEDIA_NOT_FOUND: "The media file is not in this tenant's library.",
    BlockReason.MEDIA_ITEM_COUNT: "This post has fewer or more media items than this network "
    "takes for it.",
    BlockReason.CAROUSEL_MIXED_FRAMING: "Instagram crops every carousel item to the first "
    "item's width:height, which could cut off part of an item such as a disclosure. Use items "
    "with the same framing as the first.",
    BlockReason.MEDIA_TYPE_MISMATCH: "The media file is not a type this network accepts for "
    "this post (Instagram takes JPEG images and MP4/MOV video; Facebook multi-photo posts take "
    "JPEG and PNG photos).",
    BlockReason.MEDIA_NOT_INSTAGRAM_READY: "Instagram takes a single-frame baseline JPEG. Attach "
    "the upload to the Instagram version to make that copy, then validate and approve it.",
    BlockReason.MEDIA_TOO_LARGE: "The media file is larger than this network accepts for this "
    "post.",
    BlockReason.MEDIA_ASPECT_RATIO: "The media's width:height is outside what this network "
    "accepts for this post.",
    BlockReason.MEDIA_NOT_FOR_VERSION: "The media file belongs to another creative or version.",
    BlockReason.MEDIA_NOT_AUTHORIZED: "The media file has no usage authorization for this channel.",
    BlockReason.MEDIA_AUTHORIZATION_EXPIRED: "The media file's usage authorization has expired.",
    BlockReason.CHANNEL_NOT_SUPPORTED: "Publishing to this channel is not built yet.",
    BlockReason.CONTENT_TYPE_MISMATCH: "The content type does not fit the version's post format: "
    "a text post goes out as content_type text, and only a text post does.",
    BlockReason.PUBLISHING_DISABLED: "Publishing is switched off in this environment.",
    BlockReason.MEDIA_STORAGE_UNAVAILABLE: "Media storage is not configured for the worker.",
    BlockReason.ACCOUNT_TOKEN_MISSING: "The account has no usable Meta access. Reconnect it.",
    BlockReason.ACCOUNT_TOKEN_INVALID: "Meta no longer accepts the account's access. Check or "
    "reconnect the account.",
    BlockReason.ACCOUNT_PERMISSION_MISSING: "Meta refused a permission for this account. "
    "Reconnect it with the publishing permissions.",
    BlockReason.SCHEDULE_MISSED: "The post was not sent near its scheduled time (worker outage, "
    "pause or restore). Retry it to send it now.",
}
# Origins whose Instagram images this service encoded itself (see _check_instagram_image).
_INSTAGRAM_ENCODED: Final = frozenset({AssetOrigin.GENERATED.value, AssetOrigin.CONVERTED.value})
_USABLE_AUTHORIZATION: Final = frozenset(
    {AuthorizationStatus.NO_PERSON_DECLARED, AuthorizationStatus.RECORDED}
)
# (max hashtags, max @mentions) per network, where the network states them.
_CAPTION_TAG_LIMITS: Final[Mapping[Network, tuple[int, int]]] = MappingProxyType(
    {Network.INSTAGRAM: (instagram.CAPTION_MAX_HASHTAGS, instagram.CAPTION_MAX_MENTIONS)}
)
# Content types whose items may be images or videos: each item also meets the network's own
# image or video rule (size; a carousel item also its shape).
_MIXED_ITEMS: Final = frozenset({ContentType.MULTI_IMAGE, ContentType.STORY})
# Networks that crop every item of a multi-item post to the first item's width:height. Instagram
# says so for carousels (developers.facebook.com/docs/instagram-platform/content-publishing).
# Facebook's Page photo reference describes resizing, not cropping, so its multi-photo posts are
# not refused for mixed framing.
_CROPS_TO_FIRST_ITEM: Final = frozenset({Network.INSTAGRAM})
# Two items count as the same framing when their width:height differ by at most 1% (pixel
# rounding, e.g. 1080x1350 and 1080x1349).
_FRAMING_TOLERANCE: Final = Fraction(1, 100)
# A hashtag is # and word characters (any script); a mention is @ and an Instagram username
# (letters, digits, periods, underscores). Not counted inside words or e-mail addresses.
_HASHTAG: Final = re.compile(r"(?<![\w#])#\w+")
_MENTION: Final = re.compile(r"(?<![\w@.])@[A-Za-z0-9._]+")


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
    # Every media item in the approved order; empty for text, one for a single image or video.
    asset_ids: tuple[UUID, ...]
    # The account's network: its capability record decides media and caption limits.
    network: Network
    # Which creative creative_id names: a validation-only one is cleared by its report (NRC-40).
    creative_kind: CreativeKind = CreativeKind.CREATIVE


@dataclass(frozen=True, slots=True)
class MediaObject:
    # Where the approved file is; the worker signs a short-lived URL for Meta from it.
    bucket: str
    key: str
    version_id: str | None
    mime_type: str
    # What the Threads, LinkedIn and X publishers bind a post to (and X re-checks the bytes
    # against): the asset's id, size, SHA-256 and pixel size, and whether it was AI-generated.
    asset_id: UUID | None = None
    size_bytes: int | None = None
    checksum_sha256: str | None = None
    width_px: int | None = None
    height_px: int | None = None
    generated: bool = False


@dataclass(frozen=True, slots=True)
class PublishContent:
    study_id: UUID
    # The caption that is sent (None for a Story: the Stories APIs take none).
    caption: str | None
    # Every media item, in the approved order.
    items: tuple[MediaObject, ...]

    @property
    def media(self) -> MediaObject | None:
        # The single (or first) media item.
        return self.items[0] if self.items else None


@dataclass(frozen=True, slots=True)
class ItemLimits:
    """What one media item of a post must meet, from the network's capability record."""

    mime_types: tuple[str, ...]
    max_bytes: int | None
    min_aspect_ratio: str | None
    max_aspect_ratio: str | None


async def check_content(db: AsyncSession, target: ContentTarget, now: datetime) -> PublishContent:
    """Re-read the creative, study, validation and media this publication depends on.

    Raises:
        PublicationBlockedError: the first check that fails.
    """
    client = target.creative_kind is CreativeKind.CLIENT_CREATIVE
    head = ClientCreative if client else Creative
    version = ClientCreativeVersion if client else CreativeVersion
    row = (
        await db.execute(
            select(head.current_version, head.study_id, version.caption, version.post_format)
            .join(
                version,
                (version.creative_id == head.id) & (version.version == target.creative_version),
            )
            .where(head.tenant_id == target.tenant_id, head.id == target.creative_id)
        )
    ).one_or_none()
    if row is None or row.current_version != target.creative_version:
        raise blocked(
            BlockReason.CREATIVE_EDITED,
            current_version=None if row is None else row.current_version,
        )
    study = (
        await db.execute(
            select(StudySnapshot.recruitment_status, StudySnapshot.facts)
            .where(
                StudySnapshot.tenant_id == target.tenant_id,
                StudySnapshot.study_id == row.study_id,
            )
            .order_by(StudySnapshot.version.desc())
            .limit(1)
        )
    ).one_or_none()
    if study is None or study.recruitment_status is not RecruitmentStatus.RECRUITING:
        raise blocked(BlockReason.STUDY_CLOSED)
    if missing := missing_wording(study.facts):
        raise blocked(BlockReason.STUDY_NOT_READY, missing=[wording.value for wording in missing])
    if client:
        await _check_client_report(db, target)
    else:
        try:
            await assert_generation_allowed(
                db, target.tenant_id, target.creative_id, target.creative_version
            )
        except ValidationNotPassedError as error:
            raise blocked(
                BlockReason.VALIDATION_NOT_CURRENT, status=(error.details or {}).get("status")
            ) from None
    check_post_format(row.post_format, target.content_type)
    if not client and row.post_format in VIDEO_POST_FORMATS:
        await _check_video_validated(db, target)
    story = target.content_type is ContentType.STORY
    if not story:
        # A Story is sent without its caption, so the caption limits do not apply to it.
        check_caption(target.network, row.caption)
    if target.content_type is ContentType.TEXT:
        if not (row.caption or "").strip():
            raise blocked(BlockReason.CAPTION_MISSING)
        return PublishContent(study_id=row.study_id, caption=row.caption, items=())
    items = await _check_media(db, target, row.study_id, now)
    return PublishContent(
        study_id=row.study_id, caption=None if story else row.caption, items=items
    )


async def check_version_format(
    db: AsyncSession,
    creative_id: UUID,
    version: int,
    content_type: ContentType,
    visible: Sequence[ColumnElement[bool]],
) -> None:
    """check_post_format against the stored version, among the creatives the visible filters
    allow. A missing or hidden version is left to the later checks (not found, CREATIVE_EDITED),
    so nothing is said about it. A read only, so it may run before the approval guard.

    Raises:
        PublicationBlockedError: CONTENT_TYPE_MISMATCH.
    """
    post_format = await db.scalar(
        select(CreativeVersion.post_format)
        .join(
            Creative,
            (Creative.tenant_id == CreativeVersion.tenant_id)
            & (Creative.id == CreativeVersion.creative_id),
        )
        .where(*visible, Creative.id == creative_id, CreativeVersion.version == version)
    )
    if post_format is not None:
        check_post_format(post_format, content_type)


def check_post_format(post_format: PostFormat, content_type: ContentType) -> None:
    """A text post (NRC-14) is published as content_type text, and nothing else is: a text
    version has no image to send, and an image version would go out without its image.

    Raises:
        PublicationBlockedError: CONTENT_TYPE_MISMATCH, naming both values.
    """
    if (post_format in TEXT_POST_FORMATS) != (content_type is ContentType.TEXT):
        raise blocked(
            BlockReason.CONTENT_TYPE_MISMATCH,
            content_type=content_type.value,
            post_format=post_format.value,
        )


async def _check_client_report(db: AsyncSession, target: ContentTarget) -> None:
    """A validation-only version is published only while its validation report clears it, by
    the approval gate's own rule (app.services.approval_gate.report_gate).

    Raises:
        PublicationBlockedError: VALIDATION_NOT_CURRENT, details.status the gate's blocker
            code (no active policy: NO_ACTIVE_POLICY).
    """
    loader = StateLoader(db, target.tenant_id)
    state = await client_version_state(
        db, loader, target.tenant_id, target.creative_id, target.creative_version
    )
    if state is None:
        raise blocked(BlockReason.CREATIVE_EDITED, current_version=None)
    manifest = state.manifest
    code = (
        BlockerCode.NO_ACTIVE_POLICY
        if manifest.policy is None
        else report_gate(manifest.validation_report, manifest.policy)
    )
    if code is not None:
        raise blocked(BlockReason.VALIDATION_NOT_CURRENT, status=code.value)


async def _check_video_validated(db: AsyncSession, target: ContentTarget) -> None:
    # The approval gate already required this; re-read at send time like the brief, since a new
    # policy version makes the video validate again.
    video_asset_id = await db.scalar(
        select(CreativeVersion.video_asset_id).where(
            CreativeVersion.tenant_id == target.tenant_id,
            CreativeVersion.creative_id == target.creative_id,
            CreativeVersion.version == target.creative_version,
        )
    )
    asset = None
    if video_asset_id is not None:
        asset = (
            await db.execute(
                select(Asset.checksum_sha256, Asset.s3_version_id).where(
                    Asset.tenant_id == target.tenant_id, Asset.id == video_asset_id
                )
            )
        ).one_or_none()
    if video_asset_id is None or asset is None:
        raise blocked(BlockReason.VIDEO_NOT_VALIDATED, status="NOT_VALIDATED")
    pin = AssetPin(video_asset_id, asset.checksum_sha256, asset.s3_version_id)
    try:
        await assert_video_validated(
            db, target.tenant_id, target.creative_id, target.creative_version, pin
        )
    except ValidationNotPassedError as error:
        details = error.details or {}
        raise blocked(
            BlockReason.VIDEO_NOT_VALIDATED,
            status=details.get("status"),
            validation_run_id=details.get("validation_run_id"),
        ) from None


def item_limits(
    record: CapabilityRecord, content_type: ContentType, mime_type: str
) -> ItemLimits | None:
    """The limits one media item of this content type must meet on this network.

    The content type's rule says which file types it takes; a rule that lists none (Threads'
    carousel) takes the types of the network's single image or video rule (NRC-34). A carousel
    or multi-photo item also meets that single rule: size and shape. A Story item meets the
    Story rule and the single image or video size; the Story's stated shape is for video only.
    None when the network has no rule for the content type.
    """
    rule = format_rule(record, content_type)
    if rule is None:
        return None
    if content_type not in _MIXED_ITEMS:
        return ItemLimits(
            rule.mime_types, rule.max_bytes, rule.min_aspect_ratio, rule.max_aspect_ratio
        )
    image = mime_type.startswith("image/")
    single = format_rule(record, ContentType.IMAGE if image else ContentType.VIDEO)
    max_bytes = _smaller(rule.max_bytes, None if single is None else single.max_bytes)
    # Which rule's width:height applies: a carousel item keeps the single image or video shape;
    # a Story's stated shape is for video, and a Story image has none.
    shape: FormatRule | None = single
    if content_type is ContentType.STORY:
        shape = rule if not image else None
    types = rule.mime_types or (() if single is None else single.mime_types)
    return ItemLimits(
        types,
        max_bytes,
        None if shape is None else shape.min_aspect_ratio,
        None if shape is None else shape.max_aspect_ratio,
    )


def _smaller(first: int | None, second: int | None) -> int | None:
    if first is None:
        return second
    return first if second is None else min(first, second)


def check_item_count(record: CapabilityRecord, content_type: ContentType, count: int) -> None:
    """Refuse a post whose item count is outside the rule's min_items and max_items.

    Raises:
        PublicationBlockedError: MEDIA_ITEM_COUNT, with the count and the limits in details.
    """
    rule = format_rule(record, content_type)
    if rule is None:
        return
    too_few = rule.min_items is not None and count < rule.min_items
    too_many = rule.max_items is not None and count > rule.max_items
    if too_few or too_many:
        raise blocked(
            BlockReason.MEDIA_ITEM_COUNT,
            count=count,
            min_items=rule.min_items,
            max_items=rule.max_items,
        )


async def _check_media(
    db: AsyncSession, target: ContentTarget, study_id: UUID, now: datetime
) -> tuple[MediaObject, ...]:
    # Type, size and shape come from the network's record in NRC-31's registry, the one source
    # of truth. Video duration and codecs are not known here; the provider checks them.
    record = capability_record(target.network.value)
    if record is None or not target.asset_ids:
        raise blocked(BlockReason.MEDIA_TYPE_MISMATCH)
    check_item_count(record, target.content_type, len(target.asset_ids))
    rows = (
        await db.execute(
            select(Asset, MediaUpload)
            .outerjoin(
                MediaUpload,
                (MediaUpload.tenant_id == Asset.tenant_id) & (MediaUpload.id == Asset.upload_id),
            )
            .where(Asset.tenant_id == target.tenant_id, Asset.id.in_(target.asset_ids))
        )
    ).all()
    found: dict[UUID, tuple[Asset, MediaUpload | None]] = {
        row[0].id: (row[0], row[1]) for row in rows
    }
    several = len(target.asset_ids) > 1
    items: list[MediaObject] = []
    # Every item in the approved order; the first refusal names the item's position.
    for position, asset_id in enumerate(target.asset_ids):
        try:
            items.append(_check_item(target, record, study_id, found.get(asset_id), now))
        except PublicationBlockedError as error:
            if several:
                error.details["position"] = position
            raise
    if target.content_type is ContentType.MULTI_IMAGE and target.network in _CROPS_TO_FIRST_ITEM:
        # Every item was found above, so the lookup cannot miss.
        check_carousel_framing(
            [
                (found[asset_id][0].width_px, found[asset_id][0].height_px)
                for asset_id in target.asset_ids
            ]
        )
    return tuple(items)


def check_carousel_framing(shapes: Sequence[tuple[int, int]]) -> None:
    """Refuse a carousel whose items do not all share the first item's width:height.

    Instagram crops every carousel item to the first item's ratio, so a differently framed item
    loses part of its picture, possibly a disclosure. Rather than approve crops nobody has seen,
    such a carousel is refused, at scheduling and again before sending.

    Args:
        shapes: (width, height) in pixels of each item, in the approved order.

    Raises:
        PublicationBlockedError: CAROUSEL_MIXED_FRAMING, naming the first differing item
            (details.position, from 0) and both shapes.
    """
    if len(shapes) < 2:
        return
    first_width, first_height = shapes[0]
    first = Fraction(max(first_width, 1), max(first_height, 1))
    for position, (width, height) in enumerate(shapes[1:], start=1):
        if abs(Fraction(max(width, 1), max(height, 1)) / first - 1) > _FRAMING_TOLERANCE:
            raise blocked(
                BlockReason.CAROUSEL_MIXED_FRAMING,
                position=position,
                width_px=width,
                height_px=height,
                first_width_px=first_width,
                first_height_px=first_height,
            )


def _check_item(
    target: ContentTarget,
    record: CapabilityRecord,
    study_id: UUID,
    found: tuple[Asset, MediaUpload | None] | None,
    now: datetime,
) -> MediaObject:
    if found is None:
        raise blocked(BlockReason.MEDIA_NOT_FOUND)
    asset, upload = found
    # Every image on Instagram (a carousel item or a Story too) must be one this service encoded.
    _check_instagram_image(target.network, asset)
    limits = item_limits(record, target.content_type, asset.mime_type)
    if limits is None or asset.mime_type not in limits.mime_types:
        raise blocked(BlockReason.MEDIA_TYPE_MISMATCH, mime_type=asset.mime_type)
    if limits.max_bytes is not None and asset.size_bytes > limits.max_bytes:
        raise blocked(BlockReason.MEDIA_TOO_LARGE, max_bytes=limits.max_bytes)
    _check_shape(limits, asset.width_px, asset.height_px)
    if asset.origin == AssetOrigin.CONVERTED.value:
        # An upload's Instagram copy: it belongs to one version and carries the upload's
        # authorization.
        if upload is None or (asset.creative_id, asset.creative_version) != (
            target.creative_id,
            target.creative_version,
        ):
            raise blocked(BlockReason.MEDIA_NOT_FOR_VERSION)
        _check_authorization(upload, target.network, now)
    elif asset.origin == AssetOrigin.GENERATED.value:
        if (asset.creative_id, asset.creative_version) != (
            target.creative_id,
            target.creative_version,
        ):
            raise blocked(BlockReason.MEDIA_NOT_FOR_VERSION)
    elif upload is None or asset.study_id != study_id:
        raise blocked(BlockReason.MEDIA_NOT_FOR_VERSION)
    else:
        _check_authorization(upload, target.network, now)
    return MediaObject(
        bucket=asset.bucket,
        key=asset.s3_key,
        version_id=asset.s3_version_id,
        mime_type=asset.mime_type,
        asset_id=asset.id,
        size_bytes=asset.size_bytes,
        checksum_sha256=asset.checksum_sha256,
        width_px=asset.width_px,
        height_px=asset.height_px,
        generated=asset.origin == AssetOrigin.GENERATED.value,
    )


def _check_authorization(upload: MediaUpload, network: Network, now: datetime) -> None:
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
    # The release must name this network (app.models.enums.Channel values equal Network ones).
    covers_network = network.value in upload.permitted_channels
    if upload.identifiable_person is not IdentifiablePerson.NO and not covers_network:
        raise blocked(BlockReason.MEDIA_NOT_AUTHORIZED, status=status.value, channel=network.value)


def _check_instagram_image(network: Network, asset: Asset) -> None:
    """Defence in depth for images on Instagram (rows stored before NRC-15, or by hand).

    Scheduling reads rows, not bytes, so the encoder is the proof: a generated Instagram image
    (app.services.media.fit_to_format) and an upload's Instagram copy (to_baseline_jpeg) are
    written as one baseline frame with no metadata. An upload as it was uploaded may be an MPO,
    a progressive JPEG or a PNG, so it is refused. Videos are checked by Instagram itself.
    """
    if network is not Network.INSTAGRAM or media_kind(asset.mime_type) is not MediaKind.IMAGE:
        return
    # The type itself is the format rule's check (MEDIA_TYPE_MISMATCH for an old PNG).
    if asset.origin not in _INSTAGRAM_ENCODED:
        raise blocked(
            BlockReason.MEDIA_NOT_INSTAGRAM_READY, origin=asset.origin, mime_type=asset.mime_type
        )


def check_caption(network: Network, caption: str | None) -> None:
    """Check the network's caption limits: length, hashtags and @mentions.

    Length is counted as the network counts it (caption_limits: weighted on X, emoji as bytes
    on Threads, characters elsewhere; Instagram does not say how it counts emoji).

    Raises:
        PublicationBlockedError: CAPTION_TOO_LONG, CAPTION_TOO_MANY_HASHTAGS or
            CAPTION_TOO_MANY_MENTIONS, with the count and the limit in details.
    """
    if not caption:
        return
    too_long = over_limit(network, caption)
    if too_long is not None:
        raise blocked(
            BlockReason.CAPTION_TOO_LONG, length=too_long.length, max_chars=too_long.max_chars
        )
    tag_limits = _CAPTION_TAG_LIMITS.get(network)
    if tag_limits is None:
        return
    max_hashtags, max_mentions = tag_limits
    hashtags = len(_HASHTAG.findall(caption))
    if hashtags > max_hashtags:
        raise blocked(BlockReason.CAPTION_TOO_MANY_HASHTAGS, count=hashtags, max=max_hashtags)
    mentions = len(_MENTION.findall(caption))
    if mentions > max_mentions:
        raise blocked(BlockReason.CAPTION_TOO_MANY_MENTIONS, count=mentions, max=max_mentions)


def _check_shape(limits: ItemLimits, width: int, height: int) -> None:
    if limits.min_aspect_ratio is None and limits.max_aspect_ratio is None:
        return
    unusable = width <= 0 or height <= 0
    shape = Fraction(max(width, 1), max(height, 1))
    too_narrow = limits.min_aspect_ratio is not None and shape < parse_aspect_ratio(
        limits.min_aspect_ratio
    )
    too_wide = limits.max_aspect_ratio is not None and shape > parse_aspect_ratio(
        limits.max_aspect_ratio
    )
    if unusable or too_narrow or too_wide:
        raise blocked(
            BlockReason.MEDIA_ASPECT_RATIO,
            width_px=width,
            height_px=height,
            min_aspect_ratio=limits.min_aspect_ratio,
            max_aspect_ratio=limits.max_aspect_ratio,
        )
