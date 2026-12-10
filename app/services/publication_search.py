"""The Publications page's search (POST /publications/search): read only, never writes.

Publications are found with the same visibility as GET /publications
(app.services.publications.visible_filters: tenant, the creative's study, the account's access
groups) plus the RLS tenant binding of the session. Three queries per call whatever the page
size: the per-view counts (also the total), the per-day marks and the page itself, each joined in
SQL to the account, the version's caption and the study title.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, time, timedelta
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Date, Row, Select, String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql.elements import ColumnElement

from app.auth.access import TenantContext
from app.models import (
    ChannelAccount,
    ClientCreative,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    Publication,
    Study,
)
from app.models.channel_accounts import AccountChannel
from app.models.publications import PublicationState
from app.schemas.channel_capabilities import ContentType
from app.schemas.publication_search import (
    PublicationDisplayState,
    PublicationListItem,
    PublicationSearch,
    PublicationSearchPage,
    PublicationSort,
    PublicationTargetRead,
    PublicationView,
    PublicationViewCounts,
    SortDirection,
)
from app.services.creative_owners import owner_of
from app.services.publications import visible_filters

# The backend's states as the web app shows them. VALIDATING (last checks at the due time) and
# SUBMITTING (the provider call may be in flight) are both "sending" there: PROCESSING.
DISPLAY_STATE: Final[Mapping[PublicationState, PublicationDisplayState]] = MappingProxyType(
    {
        PublicationState.QUEUED: PublicationDisplayState.QUEUED,
        PublicationState.SCHEDULED: PublicationDisplayState.SCHEDULED,
        PublicationState.VALIDATING: PublicationDisplayState.PROCESSING,
        PublicationState.SUBMITTING: PublicationDisplayState.PROCESSING,
        PublicationState.PROCESSING: PublicationDisplayState.PROCESSING,
        PublicationState.PUBLISHED: PublicationDisplayState.PUBLISHED,
        PublicationState.FAILED: PublicationDisplayState.FAILED,
        PublicationState.CANCELLED: PublicationDisplayState.CANCELLED,
        PublicationState.BLOCKED: PublicationDisplayState.BLOCKED,
        PublicationState.UNKNOWN: PublicationDisplayState.UNKNOWN,
    }
)
# What the person sees while a folded state has no message of its own.
_FOLDED_REASON: Final[Mapping[PublicationState, str]] = MappingProxyType(
    {
        PublicationState.VALIDATING: "Running the last checks before sending.",
        PublicationState.SUBMITTING: "Sending to the network now.",
    }
)
# Exactly one view per backend state (tests/test_publication_search.py checks it), so the
# counts add up to the total. PARTIAL and MANUAL, which would also be "attention", never occur.
VIEW_STATES: Final[Mapping[PublicationView, frozenset[PublicationState]]] = MappingProxyType(
    {
        PublicationView.UPCOMING: frozenset(
            {
                PublicationState.QUEUED,
                PublicationState.SCHEDULED,
                PublicationState.VALIDATING,
                PublicationState.SUBMITTING,
                PublicationState.PROCESSING,
            }
        ),
        PublicationView.ATTENTION: frozenset(
            {PublicationState.FAILED, PublicationState.BLOCKED, PublicationState.UNKNOWN}
        ),
        PublicationView.HISTORY: frozenset(
            {PublicationState.PUBLISHED, PublicationState.CANCELLED}
        ),
    }
)
_HAS_ERROR: Final = frozenset(
    {PublicationState.FAILED, PublicationState.BLOCKED, PublicationState.UNKNOWN}
)
# The UI's format names (the account's "formats"), per content type.
FORMAT_LABEL: Final[Mapping[ContentType, str]] = MappingProxyType(
    {
        ContentType.TEXT: "Text post",
        ContentType.IMAGE: "Feed image",
        ContentType.MULTI_IMAGE: "Carousel",
        ContentType.VIDEO: "Video",
        ContentType.SHORT_VIDEO: "Reel",
        ContentType.STORY: "Story",
        ContentType.LINK: "Link post",
    }
)
# A publish-now post has no zone of its own; the UI needs one and shows no wall time for it.
NO_ZONE: Final = "UTC"
# Aliases: visible_filters' EXISTS subqueries read ChannelAccount and Creative themselves, and
# would be correlated away if the outer query joined the same unaliased entities.
_Account = aliased(ChannelAccount)
_Creative = aliased(Creative)
_ClientCreative = aliased(ClientCreative)
_LIKE_ESCAPE: Final = "\\"

# A publication, its account name, its version's caption and its study title.
ItemRow = Row[Publication, str, str | None, str]


def like_pattern(words: str) -> str:
    """An ILIKE pattern matching `words` anywhere, with its own %, _ and \\ taken literally."""
    escaped = (
        words.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )
    return f"%{escaped}%"


def _backend_states(wanted: Collection[PublicationDisplayState]) -> list[PublicationState]:
    return [state for state, shown in DISPLAY_STATE.items() if shown in wanted]


def _joined[*Ts](query: Select[*Ts]) -> Select[*Ts]:
    # Joins on foreign keys, each also on the tenant. A publication has a generated creative
    # version or a validation-only one (NRC-40), so both are outer joins; the study always is.
    return (
        query.join(
            _Account,
            and_(
                _Account.tenant_id == Publication.tenant_id,
                _Account.id == Publication.channel_account_id,
            ),
        )
        .outerjoin(
            CreativeVersion,
            and_(
                CreativeVersion.tenant_id == Publication.tenant_id,
                CreativeVersion.creative_id == Publication.creative_id,
                CreativeVersion.version == Publication.creative_version,
            ),
        )
        .outerjoin(
            _Creative,
            and_(
                _Creative.tenant_id == Publication.tenant_id,
                _Creative.id == Publication.creative_id,
            ),
        )
        .outerjoin(
            ClientCreativeVersion,
            and_(
                ClientCreativeVersion.tenant_id == Publication.tenant_id,
                ClientCreativeVersion.creative_id == Publication.client_creative_id,
                ClientCreativeVersion.version == Publication.client_creative_version,
            ),
        )
        .outerjoin(
            _ClientCreative,
            and_(
                _ClientCreative.tenant_id == Publication.tenant_id,
                _ClientCreative.id == Publication.client_creative_id,
            ),
        )
        .join(
            Study,
            and_(
                Study.tenant_id == Publication.tenant_id,
                Study.id == func.coalesce(_Creative.study_id, _ClientCreative.study_id),
            ),
        )
    )


def _creative_id() -> ColumnElement[UUID]:
    return func.coalesce(Publication.creative_id, Publication.client_creative_id)


def _caption() -> ColumnElement[str | None]:
    return func.coalesce(CreativeVersion.caption, ClientCreativeVersion.caption)


def _filters(ctx: TenantContext, search: PublicationSearch) -> list[ColumnElement[bool]]:
    """Visibility and every filter except view (the counts and the calendar ignore the view)."""
    conditions = list(visible_filters(ctx))
    if search.state:
        conditions.append(Publication.state.in_(_backend_states(search.state)))
    if search.channel:
        # Networks with no account type yet (threads, tiktok, ...) match nothing.
        wanted = {network.value for network in search.channel}
        conditions.append(
            Publication.channel.in_([channel for channel in AccountChannel if channel in wanted])
        )
    if search.publish_from is not None:
        start = datetime.combine(search.publish_from, time.min)
        conditions.append(Publication.scheduled_local_time >= start)
    if search.publish_to is not None:
        end = datetime.combine(search.publish_to + timedelta(days=1), time.min)
        conditions.append(Publication.scheduled_local_time < end)
    if search.q is not None:
        pattern = like_pattern(search.q)
        conditions.append(
            or_(
                cast(Publication.id, String).ilike(pattern, escape=_LIKE_ESCAPE),
                cast(_creative_id(), String).ilike(pattern, escape=_LIKE_ESCAPE),
                _caption().ilike(pattern, escape=_LIKE_ESCAPE),
                Study.title.ilike(pattern, escape=_LIKE_ESCAPE),
                _Account.name.ilike(pattern, escape=_LIKE_ESCAPE),
            )
        )
    return conditions


def _publish_instant() -> ColumnElement[datetime]:
    # When it goes out: the wall time resolved in its zone, or for publish-now the moment it
    # was queued. Sorting by the instant keeps posts in different zones in real order.
    return case(
        (Publication.publish_now, Publication.created_at),
        else_=func.timezone(Publication.timezone, Publication.scheduled_local_time),
    )


def _order(sort: PublicationSort, direction: SortDirection) -> list[ColumnElement[Any]]:
    # Any: the sort columns are a timestamp or a UUID.
    column: ColumnElement[Any] | InstrumentedAttribute[Any]
    match sort:
        case PublicationSort.PUBLISH_AT:
            column = _publish_instant()
        case PublicationSort.CREATED_AT:
            column = Publication.created_at
        case PublicationSort.CREATIVE_ID:
            column = _creative_id()
        case _:
            raise ValueError(f"unknown sort {sort!r}")
    # Ties broken by id, so a publication never shows on two pages.
    if direction is SortDirection.DESC:
        return [column.desc(), Publication.id.desc()]
    return [column.asc(), Publication.id.asc()]


async def _view_counts(
    db: AsyncSession, conditions: Sequence[ColumnElement[bool]]
) -> dict[PublicationView, int]:
    views = list(VIEW_STATES)
    query = select(
        *(func.count().filter(Publication.state.in_(VIEW_STATES[view])) for view in views)
    ).select_from(Publication)
    row = (await db.execute(_joined(query).where(*conditions))).one()
    return {view: int(count) for view, count in zip(views, row, strict=True)}


async def _by_day(db: AsyncSession, conditions: Sequence[ColumnElement[bool]]) -> dict[str, int]:
    day = cast(Publication.scheduled_local_time, Date)
    rows = await db.execute(
        _joined(select(day, func.count()).select_from(Publication))
        .where(*conditions, Publication.scheduled_local_time.is_not(None))
        .group_by(day)
        .order_by(day)
    )
    return {on.isoformat(): int(count) for on, count in rows.all()}


def _item(row: ItemRow) -> PublicationListItem:
    publication, account_name, caption, study_title = row
    state = DISPLAY_STATE[publication.state]
    reason = (
        publication.state_message or publication.state_code or _FOLDED_REASON.get(publication.state)
    )
    local = publication.scheduled_local_time
    owner = owner_of(publication)
    return PublicationListItem(
        publication_id=publication.id,
        creative_kind=owner.kind,
        creative_id=owner.creative_id,
        creative_version=owner.version,
        study_title=study_title,
        caption=caption or "",
        publish_at=None if local is None else local.strftime("%Y-%m-%dT%H:%M:%S"),
        timezone=publication.timezone or NO_ZONE,
        state=state,
        state_reason=reason,
        created_by=publication.created_by,
        created_at=publication.created_at,
        channels=[
            PublicationTargetRead(
                account_id=publication.channel_account_id,
                channel=publication.channel,
                account_name=account_name,
                format=FORMAT_LABEL[publication.content_type],
                state=state,
                permalink=publication.permalink_url,
                error=reason if publication.state in _HAS_ERROR else None,
            )
        ],
    )


async def search_publications(
    db: AsyncSession, ctx: TenantContext, search: PublicationSearch
) -> PublicationSearchPage:
    """One page of the publications the caller can see, with the tab counts and calendar marks.

    A page past the end answers the last page (page in the answer says which).
    """
    conditions = _filters(ctx, search)
    counts = await _view_counts(db, conditions)
    total = sum(counts.values()) if search.view is None else counts[search.view]
    last_page = max(1, (total + search.page_size - 1) // search.page_size)
    page = min(search.page, last_page)
    query = _joined(
        select(Publication, _Account.name, _caption(), Study.title).select_from(Publication)
    ).where(*conditions)
    if search.view is not None:
        query = query.where(Publication.state.in_(VIEW_STATES[search.view]))
    rows = await db.execute(
        query.order_by(*_order(search.sort, search.direction))
        .limit(search.page_size)
        .offset((page - 1) * search.page_size)
    )
    return PublicationSearchPage(
        items=[_item(row) for row in rows.all()],
        total=total,
        page=page,
        page_size=search.page_size,
        counts=PublicationViewCounts(
            upcoming=counts[PublicationView.UPCOMING],
            attention=counts[PublicationView.ATTENTION],
            history=counts[PublicationView.HISTORY],
        ),
        by_day=await _by_day(db, conditions),
    )
