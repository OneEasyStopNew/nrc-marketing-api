"""Caption length as each network counts it, against the limit in its capability record.

Approvals check it for every covered account on another network than the draft's
(CAPTION_TOO_LONG), and publications check it again at scheduling and before sending. X weighs
characters (280, links 23 each), Threads counts emoji as their UTF-8 bytes (500); other networks
count characters, and a network whose record states no limit (Facebook, LinkedIn) has none here.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from app.schemas.channel_capabilities import Network
from app.services.channel_capabilities import capability_record
from app.services.threads_publishing import threads_text_length
from app.services.x_publishing import x_text_length

_COUNTERS: Final[Mapping[Network, Callable[[str], int]]] = MappingProxyType(
    {Network.X: x_text_length, Network.THREADS: threads_text_length}
)


@dataclass(frozen=True, slots=True)
class CaptionOverLimit:
    length: int
    max_chars: int


def caption_length(network: Network, caption: str) -> int:
    return _COUNTERS.get(network, len)(caption)


def over_limit(network: Network, caption: str | None) -> CaptionOverLimit | None:
    # None when the caption fits the network (or the network states no limit).
    record = capability_record(network.value)
    limit = None if record is None else record.text_max_chars
    if not caption or limit is None:
        return None
    length = caption_length(network, caption)
    return CaptionOverLimit(length, limit) if length > limit else None
