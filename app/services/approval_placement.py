"""Where an approved post may appear and who sees it (NRC-12).

An approval covers one placement: the channel, the channel account the reviewer chose, and the
version's audience, site and link. The dispatch guard compares the placement a dispatch is about
to use with the approved one, field by field, and refuses anything missing or different. Pure
functions; nothing here reads the database.

Where each field comes from:
- channel: the creative version.
- channel_account_id: the reviewer's choice, sent with the manifest request and the decision and
  bound by the manifest hash. It is not checked against connected accounts yet: those arrive
  with NRC-13 (#33), and then get_manifest and decide must resolve it first (exists in the
  tenant, visible to the reviewer, same channel as the version) -- see docs/approvals.md. Until
  then an id that is no real account can only clear a dispatch to that same id, which NRC-14's
  publications can't reference (foreign key to channel_accounts).
- audience, site, destination_url: null until NRC-2 (#32) adds them to creative versions; then
  they are read from the version row like the content.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Self
from uuid import UUID

from app.models.enums import Channel
from app.schemas.approvals import ManifestPlacement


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
    def approved(cls, placement: ManifestPlacement) -> Self:
        return cls(
            channel=placement.channel,
            channel_account_id=placement.channel_account_id,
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
