"""Where an approved post may appear and who sees it (NRC-12).

An approval covers one placement: the channel, the channel account the reviewer chose, and the
version's audience, site and link. The dispatch guard compares the placement a dispatch is about
to use with the approved one, field by field, and refuses anything missing or different. Pure
functions; nothing here reads the database.

Where each field comes from:
- channel: the creative version.
- channel_account_id: the reviewer's choice, sent with the manifest request and the decision and
  bound by the manifest hash. get_manifest and decide accept only an account in the tenant,
  visible to the reviewer through NRC-31's groups, connected and on the version's channel (404
  otherwise; NRC-49).
- audience, site, destination_url: the version's brief (NRC-2, #32), read from the version row
  like the content. NRC-14 dispatches with the version's audience and site and the link it
  posts (none yet).

NRC-68: an approval-manifest-v2 covers several accounts (placement.channel_accounts). A dispatch
is then compared with the placement of its own account: that account's network and id, and the
version's audience, site and link. An account outside the list is a mismatch. Which networks a
draft may cover at all is draft_fits_network.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Self
from uuid import UUID

from app.models.enums import TEXT_POST_FORMATS, BriefField, Channel, PostFormat, format_spec
from app.schemas.approvals import ManifestPlacement
from app.schemas.channel_capabilities import ContentType, FormatRule
from app.services.channel_capabilities import capability_record, format_rule


class PlacementField(StrEnum):
    CHANNEL = "channel"
    CHANNEL_ACCOUNT_ID = "channel_account_id"
    AUDIENCE = "audience"
    SITE = "site"
    DESTINATION_URL = "destination_url"


# Every channel publishes through one connected account, so an approval and a dispatch must both
# name it. The other fields are optional (a post without a link has no destination) but bound
# when present: a dispatch must use exactly the approved values, null included.
REQUIRED_FIELDS: Final = frozenset({PlacementField.CHANNEL_ACCOUNT_ID})


# How a post format is published, to find the network's rule in NRC-31's capability registry.
_CONTENT_TYPES: Final[Mapping[PostFormat, ContentType]] = MappingProxyType(
    {
        PostFormat.FEED_IMAGE: ContentType.IMAGE,
        PostFormat.STORY_IMAGE: ContentType.STORY,
        PostFormat.TEXT: ContentType.TEXT,
    }
)
# NRC-34, NRC-36, NRC-71: networks with no drafts of their own, and the post formats of a
# Facebook or Instagram draft an approval may cover there as they are. A text post goes out as
# the caption alone; a feed image as one image post where the network's image rule takes its type
# and size. Stories, carousels and video are not offered to them yet.
CROSS_NETWORK_FORMATS: Final[Mapping[Channel, frozenset[PostFormat]]] = MappingProxyType(
    {
        Channel.THREADS: frozenset({PostFormat.TEXT, PostFormat.FEED_IMAGE}),
        Channel.LINKEDIN: frozenset({PostFormat.TEXT, PostFormat.FEED_IMAGE}),
        Channel.X: frozenset({PostFormat.TEXT, PostFormat.FEED_IMAGE}),
    }
)


# A multi-image post has at least two images, whatever a rule leaves unsaid.
MIN_MULTI_IMAGES: Final = 2


class MissingFrom(StrEnum):
    APPROVAL = "approval"
    DISPATCH = "dispatch"


@dataclass(frozen=True, slots=True)
class DispatchPlacement:
    """Where a dispatch will publish. NRC-14 builds it from the publication it is sending."""

    channel: Channel
    channel_account_id: UUID | None
    audience: str | None = None
    site: str | None = None
    destination_url: str | None = None

    @classmethod
    def approved(cls, placement: ManifestPlacement, account_id: UUID | None = None) -> Self:
        """The approved placement for a dispatch to account_id. A single-account approval has
        one placement whatever the account; a multi-account one (NRC-68) gives that account's
        network and id, or its first account's when account_id is not covered (a mismatch)."""
        channel, approved_account = placement.channel, placement.channel_account_id
        covered = placement.channel_accounts
        if covered:
            entry = next((a for a in covered if a.channel_account_id == account_id), covered[0])
            channel, approved_account = entry.channel, entry.channel_account_id
        return cls(
            channel=channel,
            channel_account_id=approved_account,
            audience=placement.audience,
            site=placement.site,
            destination_url=placement.destination_url,
        )

    def values(self) -> Mapping[PlacementField, object]:
        return {
            PlacementField.CHANNEL: self.channel,
            PlacementField.CHANNEL_ACCOUNT_ID: self.channel_account_id,
            PlacementField.AUDIENCE: self.audience,
            PlacementField.SITE: self.site,
            PlacementField.DESTINATION_URL: self.destination_url,
        }


@dataclass(frozen=True, slots=True)
class PlacementRefusal:
    # Why a dispatch may not use the approval: required fields missing on one side, or fields
    # that differ.
    missing_from: MissingFrom | None
    fields: list[PlacementField]


def missing_fields(placement: DispatchPlacement) -> list[PlacementField]:
    values = placement.values()
    return [field for field in PlacementField if field in REQUIRED_FIELDS and values[field] is None]


def placement_refusal(
    approved: DispatchPlacement, target: DispatchPlacement
) -> PlacementRefusal | None:
    """None when the dispatch goes exactly where the approval allows; otherwise why not.

    Missing fields are reported before differences: an approval that names no account covers
    no account, whatever the dispatch says.
    """
    for side, placement in ((MissingFrom.APPROVAL, approved), (MissingFrom.DISPATCH, target)):
        missing = missing_fields(placement)
        if missing:
            return PlacementRefusal(side, missing)
    wanted = target.values()
    differing = [field for field, value in approved.values().items() if wanted[field] != value]
    return PlacementRefusal(None, differing) if differing else None


def draft_fits_network(
    channel: Channel,
    post_format: PostFormat,
    network: Channel,
    *,
    mime_type: str | None,
    has_link: bool,
    size_bytes: int | None = None,
    item_mime_types: Sequence[str] | None = None,
) -> bool:
    """Whether a draft made for channel can also be posted as is to an account on network
    (NRC-68). Conservative: the same post format must exist on that network with the same pixel
    size, the draft's image type (as generated, and as stored when known) must be one the
    network takes for that post, and the draft must carry no link field the network refuses.
    An Instagram image draft therefore fits a Facebook Page; a Facebook draft never fits
    Instagram (PNG, and link fields Instagram has no place for). Threads, LinkedIn and X take
    the formats in CROSS_NETWORK_FORMATS (see _fits_without_drafts).

    item_mime_types (NRC-32): the stored types of a carousel's images, in order. The network's
    multi_image rule must then take that many images and each of their types. Threads, LinkedIn
    and X take no list yet."""
    if network is channel:
        return True
    if network in CROSS_NETWORK_FORMATS:
        if item_mime_types is not None:
            return False
        return _fits_without_drafts(
            channel,
            post_format,
            network,
            mime_type=mime_type,
            has_link=has_link,
            size_bytes=size_bytes,
        )
    draft, target = format_spec(channel, post_format), format_spec(network, post_format)
    if draft is None or target is None:
        return False
    if (draft.width_px, draft.height_px) != (target.width_px, target.height_px):
        return False
    if draft.link_fields & target.refused_fields:
        return False
    if has_link and BriefField.DESTINATION_URL in target.refused_fields:
        return False
    if item_mime_types is not None:
        rule = multi_image_rule(network, post_format)
        if rule is None or item_count_refusal(rule, len(item_mime_types)) is not None:
            return False
        return {draft.mime_type, *item_mime_types} <= set(rule.mime_types)
    record = capability_record(network.value)
    rule = None if record is None else format_rule(record, _CONTENT_TYPES[post_format])
    if rule is None or not rule.enabled:
        return False
    types = {draft.mime_type} if mime_type is None else {draft.mime_type, mime_type}
    return types <= set(rule.mime_types)


def _fits_without_drafts(
    channel: Channel,
    post_format: PostFormat,
    network: Channel,
    *,
    mime_type: str | None,
    has_link: bool,
    size_bytes: int | None,
) -> bool:
    # The format must be offered there and built (its capability rule enabled). An image must be
    # a type and size the network's image rule takes. A draft with a link does not fit: these
    # posts go out without one (NRC-14 posts no link yet).
    if post_format not in CROSS_NETWORK_FORMATS[network] or has_link:
        return False
    record = capability_record(network.value)
    rule = None if record is None else format_rule(record, _CONTENT_TYPES[post_format])
    if rule is None or not rule.enabled:
        return False
    if post_format in TEXT_POST_FORMATS:
        return True
    draft = format_spec(channel, post_format)
    if draft is None:
        return False
    types = {draft.mime_type} if mime_type is None else {draft.mime_type, mime_type}
    if not types <= set(rule.mime_types):
        return False
    return size_bytes is None or rule.max_bytes is None or size_bytes <= rule.max_bytes


def multi_image_rule(channel: Channel, post_format: PostFormat) -> FormatRule | None:
    # The network's enabled multi_image rule, when a version of this kind may list images
    # (NRC-32: feed images only; a Story is one image).
    if post_format is not PostFormat.FEED_IMAGE:
        return None
    record = capability_record(channel.value)
    rule = None if record is None else format_rule(record, ContentType.MULTI_IMAGE)
    return rule if rule is not None and rule.enabled else None


def item_count_refusal(rule: FormatRule, count: int) -> dict[str, object] | None:
    # count, min_items and max_items when the rule does not take that many images.
    low = rule.min_items or MIN_MULTI_IMAGES
    high = rule.max_items
    if count < low or (high is not None and count > high):
        return {"count": count, "min_items": low, "max_items": high}
    return None
