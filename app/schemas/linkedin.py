# The LinkedIn connect flow and LinkedIn account details (NRC-36).

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

from pydantic import Field, StringConstraints

from app.models.linkedin import LinkedInConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead, ReturnPath
from app.schemas.common import ApiModel, RequestModel

# The author a LinkedIn account posts as; it is the account's provider_account_id.
AUTHOR_URN_PATTERN: Final = r"^urn:li:(organization:[0-9]{1,20}|person:[A-Za-z0-9_-]{1,40})$"
AuthorUrn = Annotated[str, StringConstraints(pattern=AUTHOR_URN_PATTERN)]


class LinkedInAccountKind(StrEnum):
    ORGANIZATION = "organization"
    MEMBER = "member"


class LinkedInMetrics(ApiModel):
    """Which statistics this connection may read. Not granted means unknown, never zero."""

    post_ids_available: bool = Field(description="Published post URNs are kept for analytics.")
    organization_statistics: bool
    member_statistics: bool


class LinkedInAccountRead(ApiModel):
    account: ChannelAccountRead
    kind: LinkedInAccountKind
    author_urn: str = Field(description="urn:li:organization:<id> or urn:li:person:<id>.")
    api_version: str = Field(description="Linkedin-Version header this API sends.")
    metrics: LinkedInMetrics
    reconcilable: bool = Field(
        description="An unclear submit can be checked against LinkedIn (Pages only; member "
        "posts cannot be read back)."
    )


class LinkedInConnectStart(RequestModel):
    return_path: ReturnPath = Field(
        default="/accounts",
        description="Web app path to land on after LinkedIn, e.g. /accounts. Paths only.",
    )


class LinkedInConnectStarted(ApiModel):
    connection_id: UUID
    authorization_url: str = Field(description="Send the browser here (top-level navigation).")
    expires_at: datetime


class LinkedInCandidate(ApiModel):
    kind: LinkedInAccountKind
    provider_account_id: str = Field(description="Author URN: a Page or the member.")
    name: str
    handle: str | None = Field(description="The Page's vanity name; null for members.")
    role: str | None = Field(description="The member's approved Page role; null for members.")
    can_publish: bool = Field(description="False when a role or permission is missing.")
    missing_permissions: list[str]
    already_connected: bool


class LinkedInConnectionRead(ApiModel):
    connection_id: UUID
    status: LinkedInConnectStatus
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, "
        "linkedin_error, no_accounts, account_not_offered or account_limit_reached."
    )
    expires_at: datetime
    candidates: list[LinkedInCandidate]


class LinkedInSelection(RequestModel):
    provider_account_id: AuthorUrn


class LinkedInBindRequest(RequestModel):
    accounts: list[LinkedInSelection] = Field(min_length=1, max_length=50)
