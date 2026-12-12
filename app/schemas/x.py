# The X connect flow (NRC-71). Connected accounts are ChannelAccountRead (NRC-13).

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints

from app.models.x import XConnectStatus
from app.schemas.channel_accounts import ReturnPath
from app.schemas.common import ApiModel, RequestModel

XUserId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,32}$")]


class XConnectStart(RequestModel):
    return_path: ReturnPath = Field(
        default="/accounts",
        description="Web app path to land on after X, e.g. /accounts. Paths only, no hosts.",
    )


class XConnectStarted(ApiModel):
    connection_id: UUID
    authorization_url: str = Field(description="Send the browser here (top-level navigation).")
    expires_at: datetime


class XProfileCandidate(ApiModel):
    x_user_id: str
    username: str = Field(description="The @handle, without the @.")
    name: str | None
    can_publish: bool = Field(description="False when a required permission was declined.")
    missing_permissions: list[str]
    already_connected: bool = Field(description="Already connected in this workspace.")


class XConnectionRead(ApiModel):
    connection_id: UUID
    status: XConnectStatus = Field(
        description="WAITING_FOR_X until X returns, AWAITING_SELECTION while the admin confirms "
        "the profile, then COMPLETED or FAILED."
    )
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, x_error, "
        "no_refresh_token, account_mismatch or account_limit_reached."
    )
    expires_at: datetime
    profile: XProfileCandidate | None = Field(
        description="The X account the login returned, while AWAITING_SELECTION."
    )


class XConfirmRequest(RequestModel):
    # The profile the admin saw: binding refuses any other, so a swapped login cannot slip in.
    x_user_id: XUserId
