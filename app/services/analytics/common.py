"""What every analytics query shares: the caller's scope, the time window and source freshness.

Figures are aggregated in SQL straight from the source tables when the request runs (no
projection tables), so a replayed request or a redelivered worker event, which never adds a
second job or run, can never be counted twice. Each window is read under the caller's tenant
(RLS plus an explicit tenant filter) and studies, and the date range is bounded.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Date,
    DateTime,
    SQLColumnExpression,
    Text,
    cast,
    exists,
    func,
    literal,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import column, table

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, UnknownTimeZoneError
from app.models import Creative
from app.schemas.analytics import (
    AnalyticsQuery,
    AnalyticsSource,
    AnalyticsWindow,
    LiveSource,
    Unavailable,
    UnavailableReason,
    UnavailableSource,
)

# Rates are ratios for display; four places is finer than any chart shows.
RATE_DIGITS: Final = 4
# Money is stored as integer micro-USD and sent as USD with this many places.
USD_DECIMAL_PLACES: Final = 6
# A timestamptz column; nullable ones (published_at) are filtered by in_window anyway.
Timestamp = SQLColumnExpression[datetime] | SQLColumnExpression[datetime | None]
_TIME_ZONE_NAMES = table("pg_timezone_names", column("name", Text))


@dataclass(frozen=True, slots=True)
class Scope:
    """Whose data, over which time, as one request sees it."""

    ctx: TenantContext
    window: AnalyticsWindow
    study_ids: frozenset[UUID]

    def creative_filter(self) -> tuple[ColumnElement[bool], ...]:
        # RLS already hides other tenants; the explicit filter keeps each query correct without it.
        return (Creative.tenant_id == self.ctx.tenant_id, Creative.study_id.in_(self.study_ids))

    def time_zone(self) -> ColumnElement[str]:
        return cast(literal(self.window.time_zone), Text)

    def local_day(self, timestamp: Timestamp) -> ColumnElement[date]:
        # timezone(zone, timestamptz) gives the wall-clock time there; DST is the database's job.
        return cast(func.timezone(self.time_zone(), timestamp), Date)

    def in_window(self, timestamp: Timestamp) -> ColumnElement[bool]:
        return (timestamp >= self.window.start_at) & (timestamp < self.window.end_at)


async def resolve_scope(db: AsyncSession, ctx: TenantContext, query: AnalyticsQuery) -> Scope:
    """Check the filters and turn the local dates into UTC bounds, using the database's zones.

    Raises:
        NotFoundError: study_id is not one of the caller's studies.
        UnknownTimeZoneError: time_zone is not a zone name the database knows.
    """
    if query.study_id is not None and query.study_id not in ctx.study_ids:
        raise NotFoundError("Study not found.")
    known = await db.scalar(
        select(exists().where(_TIME_ZONE_NAMES.c.name == cast(literal(query.time_zone), Text)))
    )
    if not known:
        raise UnknownTimeZoneError(details={"field": "time_zone"})
    zone = cast(literal(query.time_zone), Text)
    # The dates go in as ISO text and become local midnights in the database, so no naive
    # datetime is built in Python.
    start_local = cast(literal(query.from_date.isoformat()), DateTime)
    end_local = cast(literal((query.to_date + timedelta(days=1)).isoformat()), DateTime)
    row = (
        await db.execute(
            select(
                func.timezone(zone, start_local, type_=DateTime(timezone=True)).label("start_at"),
                func.timezone(zone, end_local, type_=DateTime(timezone=True)).label("end_at"),
                func.now(type_=DateTime(timezone=True)).label("as_of"),
            )
        )
    ).one()
    window = AnalyticsWindow(
        from_date=query.from_date,
        to_date=query.to_date,
        time_zone=query.time_zone,
        start_at=row.start_at,
        end_at=row.end_at,
        as_of=row.as_of,
        period_closed=row.end_at <= row.as_of,
    )
    studies = ctx.study_ids if query.study_id is None else frozenset({query.study_id})
    return Scope(ctx=ctx, window=window, study_ids=studies)


def usd_from_micros(micros: int) -> Decimal:
    """Integer micro-USD to USD with six places, exactly: 94000 -> Decimal("0.094000").

    scaleb only moves the decimal point, so there is no division and no rounding.
    """
    return Decimal(micros).scaleb(-USD_DECIMAL_PLACES)


def rate(part: int, whole: int) -> float | None:
    # None, not 0, when there is nothing to divide by: "no data" must not look like "0%".
    if whole == 0:
        return None
    return round(part / whole, RATE_DIGITS)


def live_source(
    scope: Scope, source: AnalyticsSource, latest_record_at: datetime | None, unsettled: int
) -> LiveSource:
    return LiveSource(
        source=source,
        as_of=scope.window.as_of,
        latest_record_at=latest_record_at,
        unsettled_records=unsettled,
        complete=scope.window.period_closed and unsettled == 0,
    )


def unavailable(reason: UnavailableReason, message: str, *depends_on: str) -> Unavailable:
    return Unavailable(reason=reason, message=message, depends_on=list(depends_on))


def unavailable_source(
    source: AnalyticsSource, reason: UnavailableReason, message: str, depends_on: Sequence[str]
) -> UnavailableSource:
    return UnavailableSource(
        source=source, reason=reason, message=message, depends_on=list(depends_on)
    )


def every_day(window: AnalyticsWindow) -> list[date]:
    # Every local day of the window (at most MAX_WINDOW_DAYS), so a day without records shows 0.
    days = (window.to_date - window.from_date).days + 1
    return [window.from_date + timedelta(days=offset) for offset in range(days)]
