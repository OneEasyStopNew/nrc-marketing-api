# The YouTube connect flow (NRC-37). Connected channels are read through the shared
# /channel-accounts schemas (app.schemas.channel_accounts).

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints

from app.models.youtube import YouTubeConnectStatus
from app.schemas.channel_accounts import ReturnPath
from app.schemas.common import ApiModel, RequestModel

ChannelId = Annotated[str, StringConstraints(pattern=r"^UC[A-Za-z0-9_-]{22}$")]


class YouTubeConnectStart(RequestModel):
    return_path: ReturnPath = Field(
        default="/accounts",
        description="Web app path to land on after Google, e.g. /accounts. Paths only, no hosts.",
    )


class YouTubeConnectStarted(ApiModel):
    connection_id: UUID
    authorization_url: str = Field(description="Send the browser here (top-level navigation).")
    expires_at: datetime


class YouTubeChannelCandidate(ApiModel):
    channel_id: str
    title: str
    handle: str | None = Field(description="The channel's @handle, when it has one.")
    can_publish: bool = Field(description="False when a permission is missing.")
    missing_permissions: list[str]
    already_connected: bool = Field(description="Already connected in this workspace.")


class YouTubeConnectionRead(ApiModel):
    connection_id: UUID
    status: YouTubeConnectStatus
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, google_error, "
        "no_refresh_token, no_channel or account_not_offered."
    )
    expires_at: datetime
    candidates: list[YouTubeChannelCandidate]


class YouTubeBindRequest(RequestModel):
    channel_id: ChannelId = Field(description="One of the connection's candidates.")
