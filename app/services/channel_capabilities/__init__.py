"""The channel capability registry (NRC-31): one versioned record per network.

How a channel plugs in (no schema change per channel):
1. Its AccountChannel value equals its Network value (e.g. "threads").
2. Its record lives in this package (threads.py, tiktok.py, ...). The connector ticket replaces
   the baseline values with the ones it verified, sets ``enabled=True`` on each content type it
   actually publishes, and bumps ``version`` whenever anything changes.
3. Its connect flow stores ``RECORD.version`` in ``channel_accounts.capability_version``.
4. Its publish path asks ``app.services.dispatch_gate`` before every send.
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
    youtube,
)

__all__ = [
    "RECORDS",
    "availability",
    "capability_record",
    "format_rule",
    "parse_aspect_ratio",
    "publishable_types",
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
        )
    }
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


def availability(state: AccountState, record: CapabilityRecord | None) -> Availability:
    blocked = _BLOCKING_STATES.get(state)
    if blocked is not None:
        return blocked
    if record is None or not any(rule.enabled for rule in record.formats):
        return Availability.NOT_BUILT
    return Availability.TEST_ONLY if state is AccountState.TEST_ONLY else Availability.AVAILABLE


def publishable_types(state: AccountState, record: CapabilityRecord | None) -> list[ContentType]:
    # Content types this app can publish to an account in this state now.
    if record is None or availability(state, record) not in PUBLISHABLE_AVAILABILITY:
        return []
    return [
        rule.content_type
        for rule in record.formats
        if rule.enabled and rule.support is not Support.UNSUPPORTED
    ]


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
