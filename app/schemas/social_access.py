# Social sets, access groups, grants, limits, the access history and publish checks (NRC-31).

import unicodedata
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from app.models.social_access import AccessEventAction, SetPermission
from app.schemas.channel_capabilities import ContentType
from app.schemas.common import ApiModel, RequestModel

MAX_NAME_CHARS = 120
MAX_DESCRIPTION_CHARS = 500


def _display_text(value: str) -> str:
    # NFC for display text, whitespace runs collapsed so names render on one line (PY-120).
    value = " ".join(unicodedata.normalize("NFC", value).split())
    if not value:
        raise ValueError("must not be blank")
    return value


DisplayName = Annotated[
    str, Field(min_length=1, max_length=MAX_NAME_CHARS), AfterValidator(_display_text)
]
Description = Annotated[
    str, Field(max_length=MAX_DESCRIPTION_CHARS), AfterValidator(lambda v: v.strip())
]
# Cognito subs are UUIDs; seeded and test users use short slugs. No spaces or control characters.
UserSub = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.@:-]{1,128}$")]


class SocialSetCreate(RequestModel):
    name: DisplayName
    description: Description | None = None


class _NamedUpdate(RequestModel):
    # Only the fields sent are changed (FA-13). description may be cleared with null; name may
    # be left out but not cleared.
    name: DisplayName | None = None
    description: Description | None = None

    @model_validator(mode="after")
    def _name_not_cleared(self) -> Self:
        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name cannot be null; leave it out to keep the current name")
        return self


class SocialSetUpdate(_NamedUpdate):
    pass


class SocialSetRead(ApiModel):
    id: UUID
    name: str
    description: str | None
    account_count: int
    permission: SetPermission | None = Field(
        description="The caller's permission through their access groups; null for admins who "
        "manage the set without being in a granted group."
    )
    created_by: str
    created_at: datetime
    updated_at: datetime


class SocialSetPage(ApiModel):
    items: list[SocialSetRead]
    next_cursor: UUID | None


class SetAccountBinding(ApiModel):
    social_set_id: UUID
    account_id: UUID
    moved_from: UUID | None = Field(description="The set the account was in before, if any.")
    added_by: str
    added_at: datetime


class AccessGroupCreate(RequestModel):
    name: DisplayName
    description: Description | None = None


class AccessGroupUpdate(_NamedUpdate):
    pass


class GroupGrantRead(ApiModel):
    social_set_id: UUID
    social_set_name: str
    permission: SetPermission
    granted_by: str
    granted_at: datetime


class GroupMemberRead(ApiModel):
    user_sub: str
    display_name: str | None
    added_by: str
    added_at: datetime


class AccessGroupRead(ApiModel):
    id: UUID
    name: str
    description: str | None
    member_count: int
    grant_count: int
    created_by: str
    created_at: datetime
    updated_at: datetime


class AccessGroupPage(ApiModel):
    items: list[AccessGroupRead]
    next_cursor: UUID | None


class AccessGroupDetail(AccessGroupRead):
    members: list[GroupMemberRead] = Field(description="At most 500 members.")
    grants: list[GroupGrantRead] = Field(description="At most 200 grants.")


class GrantRequest(RequestModel):
    permission: SetPermission


class LimitName(StrEnum):
    MAX_CONNECTED_ACCOUNTS = "max_connected_accounts"
    MAX_SOCIAL_SETS = "max_social_sets"
    MAX_ACCOUNTS_PER_SET = "max_accounts_per_set"


class SocialLimits(ApiModel):
    # null: no limit configured.
    max_connected_accounts: int | None
    max_social_sets: int | None
    max_accounts_per_set: int | None


class SocialUsage(ApiModel):
    connected_accounts: int = Field(description="Accounts in any state except DISCONNECTED.")
    social_sets: int


class Overage(ApiModel):
    """Usage above a configured limit. Nothing is deleted; only new additions are refused."""

    limit: LimitName
    configured: int
    used: int
    over_by: int
    social_set_id: UUID | None = Field(description="For max_accounts_per_set: which set.")
    remedy: str


class SocialLimitsRead(ApiModel):
    limits: SocialLimits
    usage: SocialUsage
    overages: list[Overage]


class AccessEventRead(ApiModel):
    id: UUID
    occurred_at: datetime
    actor: str | None = Field(description="Cognito sub; null for system changes.")
    action: AccessEventAction
    account_id: UUID | None
    social_set_id: UUID | None
    group_id: UUID | None
    subject_sub: str | None
    details: dict[str, object]


class AccessEventPage(ApiModel):
    # Newest first.
    items: list[AccessEventRead]
    next_cursor: UUID | None


class DispatchBlock(StrEnum):
    """Why a publish check or dispatch was refused. The frontend and NRC-14 branch on these."""

    ACCOUNT_NOT_FOUND = "ACCOUNT_NOT_FOUND"
    # The actor's membership is inactive, or their roles lack publication:manage.
    ROLE_NOT_ALLOWED = "ROLE_NOT_ALLOWED"
    # The actor has no access to the study the post is for. Groups never grant studies.
    STUDY_NOT_ALLOWED = "STUDY_NOT_ALLOWED"
    # The account is in no social set, or was moved to another set after scheduling.
    ACCOUNT_NOT_IN_SET = "ACCOUNT_NOT_IN_SET"
    # None of the actor's access groups has publish on the account's set.
    GROUP_PERMISSION_MISSING = "GROUP_PERMISSION_MISSING"
    # Disconnected, expired, revoked, scope missing, app review pending, or not built.
    ACCOUNT_NOT_PUBLISHABLE = "ACCOUNT_NOT_PUBLISHABLE"
    # The network record changed since scheduling; the post needs a fresh approval.
    CAPABILITY_CHANGED = "CAPABILITY_CHANGED"
    # The content type is unsupported by the provider or not built in this app.
    CONTENT_TYPE_NOT_AVAILABLE = "CONTENT_TYPE_NOT_AVAILABLE"


class PublishCheckRequest(RequestModel):
    account_id: UUID
    content_type: ContentType
    study_id: UUID


class DispatchAuthorization(ApiModel):
    """What a scheduled post was authorized against. NRC-14 stores it with the publication and
    hands it back to app.services.dispatch_gate.check_dispatch before sending."""

    tenant_id: UUID
    actor_sub: str
    account_id: UUID
    social_set_id: UUID
    study_id: UUID
    content_type: ContentType
    capability_version: str
    authorized_at: datetime


class PublishCheckRead(ApiModel):
    allowed: bool
    reason: DispatchBlock | None
    message: str
    details: dict[str, object]
    authorization: DispatchAuthorization | None = Field(
        description="Present when allowed: what scheduling would record."
    )
