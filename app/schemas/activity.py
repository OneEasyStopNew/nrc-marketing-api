# What changed in the tenant, newest first (Home's recent activity): drafts started, review
# decisions and posts scheduled, each with who did it by name.

from datetime import date, datetime
from typing import Annotated, Final, Literal

from pydantic import Field, StringConstraints

from app.schemas.common import ApiModel, RequestModel

ACTIVITY_PAGE_SIZES: Final = (10, 20, 30, 50)


class ActivityQuery(RequestModel):
    q: Annotated[str, StringConstraints(max_length=200)] | None = Field(
        default=None, description="Words in the person, the action or the item, case ignored."
    )
    from_: date | None = Field(default=None, alias="from", description="UTC day, included.")
    to: date | None = Field(default=None, description="UTC day, included.")
    sort: Literal["at"] = "at"
    direction: Literal["asc", "desc"] = "desc"
    page: int = Field(default=1, ge=1, le=10_000)
    page_size: Literal[10, 20, 30, 50] = 10


class ActivityItem(ApiModel):
    id: str = Field(description="Stable per entry: the kind and the row it comes from.")
    at: datetime
    actor: str = Field(description="Who did it: their name, else their user id.")
    action: str = Field(description='What they did, e.g. "started a draft".')
    target: str = Field(description="The post, in its first words, with its study.")
    href: str | None = Field(description="Where the web app opens it.")


class ActivityPage(ApiModel):
    items: list[ActivityItem]
    total: int
    page: int
    page_size: int
