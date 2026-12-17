# One check for the plain email addresses the alert emails use: the sender setting and, in the
# ops script, each recipient. No display name, no comment, no quoted local part.

import re
from typing import Final

# RFC 5321 limit for a forward path, brackets excluded.
MAX_EMAIL_ADDRESS_CHARS: Final = 254
_MAX_LOCAL_CHARS: Final = 64
# Dot-separated atoms of the characters RFC 5322 allows unquoted: no spaces, quotes, commas,
# angle brackets or control characters, so nothing in it can add a header line or a recipient.
_LOCAL_PART: Final = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
# A DNS host name with at least one dot and an alphabetic top-level label.
_DOMAIN: Final = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def normalize_email_address(value: str) -> str:
    """Return the lower-cased address, or raise ValueError.

    The error never includes the address, so a caller can show it in a log or an error body.
    Lower-casing is how the recipients table compares addresses; mail systems treat the domain as
    case-insensitive and the same mailbox in practice.
    """
    # isascii first: str.lower() maps some non-ASCII characters (the Kelvin sign) to ASCII ones.
    if not value.isascii() or len(value) > MAX_EMAIL_ADDRESS_CHARS:
        raise ValueError("not a plain ASCII email address of at most 254 characters")
    address = value.lower()
    local, separator, domain = address.rpartition("@")
    if (
        not separator
        or len(local) > _MAX_LOCAL_CHARS
        or not _LOCAL_PART.fullmatch(local)
        or not _DOMAIN.fullmatch(domain)
    ):
        raise ValueError("not a plain email address (name@domain, no display name or spaces)")
    return address
