# The Threads connect flow (NRC-34). Connected accounts are ChannelAccountRead (NRC-13).

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field, StringConstraints

from app.models.channel_accounts import ConnectStatus
from app.schemas.channel_accounts import ReturnPath
from app.schemas.common import ApiModel, RequestModel

ThreadsUserId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,64}$")]


class ThreadsConnectStart(RequestModel):
    return_path: ReturnPath = Field(
        default="/accounts",
        description="Web app path to land on after Threads, e.g. /accounts. Paths only.",
    )


class ThreadsConnectStarted(ApiModel):
    connection_id: UUID
    authorization_url: str = Field(description="Send the browser here (top-level navigation).")
    expires_at: datetime


class ThreadsProfileCandidate(ApiModel):
    threads_user_id: str
    username: str | None
    name: str | None
    can_publish: bool = Field(description="False when a required permission was declined.")
    missing_permissions: list[str]
    already_connected: bool


class ThreadsConnectionRead(ApiModel):
    connection_id: UUID
    status: ConnectStatus = Field(
        description="WAITING_FOR_META until Threads returns, AWAITING_SELECTION while the admin "
        "confirms the profile, then COMPLETED or FAILED."
    )
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, threads_error, "
        "account_mismatch or account_limit_reached."
    )
    expires_at: datetime
    profile: ThreadsProfileCandidate | None = Field(
        description="The Threads profile the login returned, while AWAITING_SELECTION."
    )


class ThreadsConfirmRequest(RequestModel):
    # The profile the admin saw: binding refuses any other, so a swapped login cannot slip in.
    threads_user_id: ThreadsUserId
