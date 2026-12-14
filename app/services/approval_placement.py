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
- post_format: the version's, bound by the manifest. It decides which content types the
  approval may be published as (CONTENT_TYPES_BY_FORMAT, NRC-32): a Story approval covers a
  Story only, a feed approval never covers a Story, and a text approval covers a text post only.

NRC-68: an approval-manifest-v2 covers several accounts (placement.channel_accounts). A dispatch
is then compared with the placement of its own account: that account's network and id, and the
version's audience, site and link. An account outside the list is a mismatch. Which networks a
draft may cover at all is draft_fits_network.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Self
from uuid import UUID

from app.models.enums import TEXT_POST_FORMATS, BriefField, Channel, PostFormat, format_spec
from app.schemas.approvals import ManifestPlacement
from app.schemas.channel_capabilities import ContentType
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


# The content types each approved post format may be published as. Feed formats cover feed
# posts; the approved media (asset_ids) still has to match, so a feed_image approval in practice
# covers its image post. A text approval (NRC-14) covers a text post only, and only it does, as
# check_post_format requires. A format missing here covers nothing (fail closed).
CONTENT_TYPES_BY_FORMAT: Final[Mapping[PostFormat, frozenset[ContentType]]] = MappingProxyType(
    {
        PostFormat.FEED_IMAGE: frozenset(
            {ContentType.IMAGE, ContentType.MULTI_IMAGE, ContentType.SHORT_VIDEO}
        ),
        PostFormat.STORY_IMAGE: frozenset({ContentType.STORY}),
        # A Reel approval covers its Reel only (NRC-9).
        PostFormat.SHORT_VIDEO: frozenset({ContentType.SHORT_VIDEO}),
        PostFormat.TEXT: frozenset({ContentType.TEXT}),
    }
)
# What a publication that names no content_type is published as; also how a post format is
# looked up in a network's rules in NRC-31's capability registry.
DEFAULT_CONTENT_TYPE: Final[Mapping[PostFormat, ContentType]] = MappingProxyType(
    {
        PostFormat.FEED_IMAGE: ContentType.IMAGE,
        PostFormat.STORY_IMAGE: ContentType.STORY,
        PostFormat.SHORT_VIDEO: ContentType.SHORT_VIDEO,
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


def approved_content_type(
    post_format: PostFormat, requested: ContentType | None
) -> ContentType | None:
    # What a publication of this approved format goes out as: the requested type when the
    # format covers it, the format's default when none is requested, else None (refused).
    wanted = DEFAULT_CONTENT_TYPE.get(post_format) if requested is None else requested
    if wanted is None or wanted not in CONTENT_TYPES_BY_FORMAT.get(post_format, frozenset()):
        return None
    return wanted


def draft_fits_network(
    channel: Channel,
    post_format: PostFormat,
    network: Channel,
    *,
    mime_type: str | None,
    has_link: bool,
    size_bytes: int | None = None,
) -> bool:
    """Whether a draft made for channel can also be posted as is to an account on network
    (NRC-68). Conservative: the same post format must exist on that network with the same pixel
    size, the draft's image type (as generated, and as stored when known) must be one the
    network takes for that post, and the draft must carry no link field the network refuses.
    An Instagram image draft therefore fits a Facebook Page; a Facebook draft never fits
    Instagram (PNG, and link fields Instagram has no place for). Threads, LinkedIn and X take
    the formats in CROSS_NETWORK_FORMATS (see _fits_without_drafts)."""
    if network is channel:
        return True
    if network in CROSS_NETWORK_FORMATS:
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
    record = capability_record(network.value)
    rule = None if record is None else format_rule(record, DEFAULT_CONTENT_TYPE[post_format])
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
    rule = None if record is None else format_rule(record, DEFAULT_CONTENT_TYPE[post_format])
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
