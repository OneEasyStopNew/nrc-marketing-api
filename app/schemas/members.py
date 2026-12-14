# The tenant's people by name: a name lookup for the "who did it" fields that carry only
# a user id, and the members list behind the name picker. Names are memberships.display_name, set
# by an operator (scripts.grant_access or scripts.set_display_names); null where none is set.

from datetime import datetime
from typing import Annotated, Final

from pydantic import Field, StringConstraints

from app.auth.access import Role
from app.schemas.common import ApiModel, RequestModel

MAX_LOOKUP_IDS: Final = 200
MAX_MEMBERS_PAGE: Final = 100

UserSub = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class MemberLookupRequest(RequestModel):
    user_subs: list[UserSub] = Field(
        min_length=1,
        max_length=MAX_LOOKUP_IDS,
        description=(
            "User ids (Cognito sub) from any field that names who did something, up to 200. "
            "Repeats are answered once."
        ),
    )


class MemberName(ApiModel):
    user_sub: str
    display_name: str | None = Field(
        description="The member's name in this tenant; null when none is set or not a member."
    )


class MemberLookupRead(ApiModel):
    items: list[MemberName] = Field(description="One entry per distinct id asked for, in order.")


class MemberRead(ApiModel):
    user_sub: str
    display_name: str | None
    roles: list[Role]
    is_active: bool
    created_at: datetime


class MemberPage(ApiModel):
    items: list[MemberRead]
    total: int = Field(description="Members matching q, across every page.")
    page: int
    page_size: int
