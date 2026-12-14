"""The channel capability registry (NRC-31): one versioned record per network.

How a channel plugs in (no schema change per channel):
1. Its AccountChannel value equals its Network value (e.g. "threads").
2. Its record lives in this package (threads.py, tiktok.py, ...). The connector ticket replaces
   the baseline values with the ones it verified, sets ``enabled=True`` on each content type it
   actually publishes, and bumps ``version`` whenever anything changes.
3. Its connect flow stores ``RECORD.version`` in ``channel_accounts.capability_version``.
4. Its publish path asks ``app.services.dispatch_gate`` before every send.
5. When POST /publications and the scheduler send to it, add it to ``PUBLISH_FLOW_NETWORKS``;
   until then ``publishing_available`` stays false for its accounts.
"""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from types import MappingProxyType
from typing import Final

from app.models.channel_accounts import AccountState
from app.schemas.channel_capabilities import (
    Availability,
    CapabilityRecord,
    ChannelCapabilityRead,
    ChannelStatus,
    ConnectionState,
    ContentType,
    FormatRule,
    Network,
    Support,
)
from app.services.channel_capabilities import (
    facebook,
    instagram,
    linkedin,
    pinterest,
    snapchat,
    threads,
    tiktok,
    x,
    youtube,
)

__all__ = [
    "FLOW_CONTENT_TYPES",
    "PUBLISH_FLOW_NETWORKS",
    "RECORDS",
    "WAITING_FOR_PLATFORM_APPROVAL",
    "availability",
    "capability_record",
    "channel_read",
    "channel_status",
    "connection_state",
    "flow_sends",
    "format_rule",
    "parse_aspect_ratio",
    "publishable_types",
    "publishing_available",
    "render_matrix",
]

RECORDS: Final[Mapping[Network, CapabilityRecord]] = MappingProxyType(
    {
        record.network: record
        for record in (
            facebook.RECORD,
            instagram.RECORD,
            threads.RECORD,
            tiktok.RECORD,
            linkedin.RECORD,
            youtube.RECORD,
            pinterest.RECORD,
            snapchat.RECORD,
            x.RECORD,
        )
    }
)
# Networks POST /publications and the NRC-14 scheduler send to now (NRC-14 Facebook, NRC-15
# Instagram, NRC-34 Threads, NRC-36 LinkedIn, NRC-71 X). TikTok and YouTube have publish clients,
# but nothing routes a publication to them yet.
PUBLISH_FLOW_NETWORKS: Final = frozenset(
    {Network.FACEBOOK, Network.INSTAGRAM, Network.THREADS, Network.LINKEDIN, Network.X}
)
# Where the flow sends fewer content types than the record enables: approvals cover text and
# single image posts for these networks, and an approved image list (NRC-32) for Threads and
# LinkedIn (app.services.approval_placement.CROSS_NETWORK_FORMATS). No video yet.
_SINGLE_POSTS: Final = frozenset({ContentType.TEXT, ContentType.IMAGE})
FLOW_CONTENT_TYPES: Final[Mapping[Network, frozenset[ContentType]]] = MappingProxyType(
    {
        Network.THREADS: _SINGLE_POSTS | {ContentType.MULTI_IMAGE},
        Network.LINKEDIN: _SINGLE_POSTS | {ContentType.MULTI_IMAGE},
        Network.X: _SINGLE_POSTS,
    }
)
# Networks whose provider has not given this app access yet (no approved developer app, so no
# credentials and no connector). Their accounts show waiting_for_platform_approval, except a
# TEST_ONLY account: X stores that only for a listed test account in X_ACCESS_MODE=test_only.
WAITING_FOR_PLATFORM_APPROVAL: Final[Mapping[Network, str]] = MappingProxyType(
    {
        Network.X: "Waiting for platform access: the X connector (NRC-71) is built, but NRC's "
        "X app has no X API access and OAuth 2.0 credentials yet.",
    }
)
_NOT_BUILT_REASON: Final = "This app does not send posts to this channel yet."
_TEST_ONLY_REASON: Final = (
    "Test accounts only: staging publishes to X only from the test X accounts."
)

# Account states that say why publishing is blocked, before the registry is consulted.
_BLOCKING_STATES: Final[Mapping[AccountState, Availability]] = MappingProxyType(
    {
        AccountState.DISCONNECTED: Availability.DISCONNECTED,
        AccountState.EXPIRED: Availability.EXPIRED,
        AccountState.REVOKED: Availability.REVOKED,
        AccountState.PERMISSION_MISSING: Availability.SCOPE_MISSING,
        AccountState.PENDING_APP_REVIEW: Availability.APP_REVIEW_PENDING,
    }
)
_CONNECTION_STATES: Final[Mapping[Availability, ConnectionState]] = MappingProxyType(
    {
        Availability.DISCONNECTED: ConnectionState.DISCONNECTED,
        Availability.EXPIRED: ConnectionState.EXPIRED,
        Availability.REVOKED: ConnectionState.REVOKED,
        Availability.SCOPE_MISSING: ConnectionState.SCOPE_MISSING,
        Availability.APP_REVIEW_PENDING: ConnectionState.WAITING_FOR_PLATFORM_APPROVAL,
        Availability.TEST_ONLY: ConnectionState.TEST_ONLY,
    }
)
PUBLISHABLE_AVAILABILITY: Final = frozenset({Availability.AVAILABLE, Availability.TEST_ONLY})


def capability_record(network: str) -> CapabilityRecord | None:
    """The record for a network value (an AccountChannel or Network string), if registered."""
    try:
        return RECORDS.get(Network(network))
    except ValueError:
        return None


def format_rule(record: CapabilityRecord, content_type: ContentType) -> FormatRule | None:
    return next((rule for rule in record.formats if rule.content_type is content_type), None)


def parse_aspect_ratio(value: str) -> Fraction:
    # "4:5", "1.91:1", "0.01:1" as exact fractions. Registry values, so a bad one is a bug.
    try:
        width, height = (Decimal(part) for part in value.split(":"))
        return Fraction(width) / Fraction(height)
    except (InvalidOperation, ValueError, ZeroDivisionError) as error:
        raise ValueError(f"invalid aspect ratio in the capability registry: {value!r}") from error


def _waiting(state: AccountState, record: CapabilityRecord) -> bool:
    return record.network in WAITING_FOR_PLATFORM_APPROVAL and state is not AccountState.TEST_ONLY


def availability(state: AccountState, record: CapabilityRecord | None) -> Availability:
    blocked = _BLOCKING_STATES.get(state)
    if blocked is not None:
        return blocked
    if record is not None and _waiting(state, record):
        return Availability.APP_REVIEW_PENDING
    if record is None or not any(rule.enabled for rule in record.formats):
        return Availability.NOT_BUILT
    return Availability.TEST_ONLY if state is AccountState.TEST_ONLY else Availability.AVAILABLE


def flow_sends(network: Network, content_type: ContentType) -> bool:
    # Whether the publish flow routes this content type to the network (FLOW_CONTENT_TYPES).
    types = FLOW_CONTENT_TYPES.get(network)
    return types is None or content_type in types


def publishable_types(state: AccountState, record: CapabilityRecord | None) -> list[ContentType]:
    # Content types this app can publish to an account in this state now.
    if record is None or availability(state, record) not in PUBLISHABLE_AVAILABILITY:
        return []
    return [
        rule.content_type
        for rule in record.formats
        if rule.enabled
        and rule.support is not Support.UNSUPPORTED
        and flow_sends(record.network, rule.content_type)
    ]


def channel_status(record: CapabilityRecord) -> ChannelStatus:
    if record.network in WAITING_FOR_PLATFORM_APPROVAL:
        return ChannelStatus.WAITING_FOR_PLATFORM_APPROVAL
    if record.network in PUBLISH_FLOW_NETWORKS and any(rule.enabled for rule in record.formats):
        return ChannelStatus.READY
    return ChannelStatus.NOT_BUILT


def publishing_available(state: AccountState, record: CapabilityRecord | None) -> bool:
    # True only when the account's state allows it and the publish flow sends to its channel. A
    # test account of a waiting channel counts once the flow sends to that channel.
    if record is None or _waiting(state, record):
        return False
    if record.network not in PUBLISH_FLOW_NETWORKS:
        return False
    return bool(publishable_types(state, record))


def connection_state(state: AccountState, record: CapabilityRecord | None) -> ConnectionState:
    known = _CONNECTION_STATES.get(availability(state, record))
    if known is not None:
        return known
    if record is not None and channel_status(record) is ChannelStatus.READY:
        return ConnectionState.READY
    return ConnectionState.CONNECTED


def channel_read(record: CapabilityRecord, *, x_test_only: bool = False) -> ChannelCapabilityRead:
    # x_test_only: X_ACCESS_MODE=test_only. X stays waiting for everyone else, so only the reason
    # changes; each account's publishing_available says whether it can publish.
    status = channel_status(record)
    ready = status is ChannelStatus.READY
    reason = WAITING_FOR_PLATFORM_APPROVAL.get(record.network, _NOT_BUILT_REASON)
    if x_test_only and record.network is Network.X:
        reason = _TEST_ONLY_REASON
    types = publishable_types(AccountState.CONNECTED, record) if ready else []
    return ChannelCapabilityRead(
        **record.model_dump(),
        status=status,
        publishing_available=ready,
        status_reason=None if ready else reason,
        publishable_content_types=types,
    )


def _cell(rule: FormatRule | None) -> str:
    if rule is None:
        return "not stated"
    return f"{rule.support.value}, built" if rule.enabled else rule.support.value


def render_matrix() -> str:
    """The format matrix as a Markdown table; docs/social-accounts.md embeds this exact text."""
    header = "| Network | " + " | ".join(t.value for t in ContentType) + " |"
    divider = "|---" * (len(ContentType) + 1) + "|"
    rows = [
        f"| {record.network.value} | "
        + " | ".join(_cell(format_rule(record, t)) for t in ContentType)
        + " |"
        for record in RECORDS.values()
    ]
    return "\n".join([header, divider, *rows])
