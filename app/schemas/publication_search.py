# The Publications page's search (POST /publications/search): one page of publications in the
# shape the web app reads (web PR #17, workspace.ts PublicationSchema / PublicationPageSchema),
# with the tab counts and the calendar's per-day marks.

import re
import unicodedata
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from app.models.channel_accounts import AccountChannel
from app.models.enums import CreativeKind
from app.schemas.common import ApiModel, RequestModel

MAX_SEARCH_CHARS: Final = 200
# Far past any real list; the service also answers a page past the end with the last page.
MAX_PAGE: Final = 100_000
_ISO_DAY: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# Local wall time as the UI reads it: no offset, no fraction.
WALL_TIME_PATTERN: Final = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$"


class PublicationView(StrEnum):
    """The tabs of the Publications page. Every publication is in exactly one view."""

    UPCOMING = "upcoming"
    ATTENTION = "attention"
    HISTORY = "history"


class PublicationDisplayState(StrEnum):
    """The publication states the web app knows (workspace.ts PublicationState).

    The backend's own states are folded into these (app.services.publication_search
    DISPLAY_STATE). PARTIAL and MANUAL are part of the UI's set but never sent today: a
    publication goes to one account, and every account publishes through the API.
    """

    SCHEDULED = "SCHEDULED"
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    PUBLISHED = "PUBLISHED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"
    MANUAL = "MANUAL"


class SocialNetwork(StrEnum):
    """Networks the UI can filter on (workspace.ts SocialChannel). Only Facebook and Instagram
    accounts exist today; the others are accepted and match nothing."""

    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    THREADS = "threads"
    TIKTOK = "tiktok"
    LINKEDIN = "linkedin"
    YOUTUBE = "youtube"
    PINTEREST = "pinterest"
    SNAPCHAT = "snapchat"


class PublicationSort(StrEnum):
    PUBLISH_AT = "publish_at"
    CREATED_AT = "created_at"
    CREATIVE_ID = "creative_id"


class SortDirection(StrEnum):
    ASC = "asc"
    DESC = "desc"


def _iso_day(value: object) -> object:
    # Only YYYY-MM-DD: pydantic would also take a number of seconds or a full timestamp.
    if not isinstance(value, str) or _ISO_DAY.fullmatch(value) is None:
        raise ValueError("must be a date as YYYY-MM-DD")
    return value


def _search_words(value: str) -> str | None:
    # NFC so composed and decomposed accents match the stored text; blank means no search.
    value = unicodedata.normalize("NFC", value).strip()
    if len(value) > MAX_SEARCH_CHARS:
        raise ValueError(f"must be at most {MAX_SEARCH_CHARS} characters")
    return value or None


IsoDay = Annotated[date, BeforeValidator(_iso_day), Field(examples=["2026-12-10"])]
SearchWords = Annotated[str, Field(max_length=MAX_SEARCH_CHARS), AfterValidator(_search_words)]


class PublicationSearch(RequestModel):
    """Filters, sort and page of the Publications page. Arrays mean "any of these"; an empty
    or missing array means no filter."""

    view: PublicationView | None = Field(
        default=None, description="Only publications in this view. Left out: every view."
    )
    state: list[PublicationDisplayState] | None = Field(
        default=None, max_length=len(PublicationDisplayState)
    )
    channel: list[SocialNetwork] | None = Field(
        default=None,
        max_length=len(SocialNetwork),
        description="Publications to an account on one of these networks.",
    )
    publish_from: IsoDay | None = Field(
        default=None,
        description="Day of the local wall time (publish_at), included. Publish-now posts have "
        "no wall time and are left out when a day is given.",
    )
    publish_to: IsoDay | None = Field(default=None, description="Last day included.")
    q: SearchWords | None = Field(
        default=None,
        description="Words in the publication or creative id, the caption, the study title or "
        "the account name. Case does not matter.",
    )
    sort: PublicationSort
    direction: SortDirection
    page: int = Field(ge=1, le=MAX_PAGE, description="From 1; past the end: the last page.")
    page_size: Literal[10, 20, 30, 50]

    @model_validator(mode="after")
    def _days_in_order(self) -> Self:
        if (
            self.publish_from is not None
            and self.publish_to is not None
            and self.publish_from > self.publish_to
        ):
            raise ValueError("publish_from must not be after publish_to")
        return self


class PublicationTargetRead(ApiModel):
    """The one channel account a publication goes to (a backend publication has one target)."""

    account_id: UUID
    channel: AccountChannel
    account_name: str
    format: str = Field(description="What the account receives, e.g. Feed image, Reel.")
    state: PublicationDisplayState
    permalink: str | None = Field(description="Set only once the network confirmed the post.")
    error: str | None = Field(description="Why it is FAILED, BLOCKED or UNKNOWN.")


class PublicationListItem(ApiModel):
    publication_id: UUID
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE,
        description="Which creative creative_id names: client_creative for a validation-only "
        "post (NRC-40).",
    )
    creative_id: UUID
    creative_version: int
    study_title: str
    caption: str = Field(description="The approved version's caption; empty when it has none.")
    publish_at: str | None = Field(
        pattern=WALL_TIME_PATTERN,
        description="Local wall time in timezone, no offset. Null: published as soon as possible.",
        examples=["2026-12-10T09:30:00"],
    )
    timezone: str = Field(description="IANA zone of publish_at; UTC for a publish-now post.")
    state: PublicationDisplayState
    state_reason: str | None
    created_by: str
    created_at: datetime
    channels: list[PublicationTargetRead]


class PublicationViewCounts(ApiModel):
    upcoming: int = Field(ge=0)
    attention: int = Field(ge=0)
    history: int = Field(ge=0)


class PublicationSearchPage(ApiModel):
    items: list[PublicationListItem]
    total: int = Field(ge=0, description="Publications matching every filter.")
    page: int = Field(ge=1, description="The page returned; lower than asked past the end.")
    page_size: int
    counts: PublicationViewCounts = Field(
        description="Publications matching every filter except view, per view (the tabs)."
    )
    by_day: dict[str, int] = Field(
        description="Publications matching every filter except view, per day (YYYY-MM-DD) of "
        "publish_at (the calendar). Publish-now posts have no day.",
        examples=[{"2026-12-10": 2}],
    )
