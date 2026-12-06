# Shared pieces of the numbered-page list searches (POST /creatives/search, POST /approvals/search).

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from sqlalchemy import ColumnElement, UnaryExpression, or_
from sqlalchemy.sql.elements import KeyedColumnElement


def day_range(
    column: KeyedColumnElement[datetime], start: date | None, end: date | None
) -> list[ColumnElement[bool]]:
    """Both days included, as whole UTC days: the tenant has no time zone setting yet."""
    conditions: list[ColumnElement[bool]] = []
    if start is not None:
        conditions.append(column >= datetime.combine(start, time.min, UTC))
    if end is not None:
        conditions.append(column < datetime.combine(end + timedelta(days=1), time.min, UTC))
    return conditions


def text_match(
    words: str, columns: Iterable[KeyedColumnElement[str | None]]
) -> ColumnElement[bool]:
    """Case-insensitive substring search over the columns. autoescape escapes %, _ and the escape
    character itself, so the words are matched literally and always sent as a bound parameter."""
    return or_(*(column.icontains(words, autoescape=True) for column in columns))


def page_number(requested: int, total: int, page_size: int) -> int:
    """The page to return: the one asked for, or the last one when it is past the end."""
    last = max(1, -(-total // page_size))
    return min(requested, last)


def order(
    column: KeyedColumnElement[object] | None,
    direction: Literal["asc", "desc"],
    tiebreak: KeyedColumnElement[object],
) -> list[UnaryExpression[object]]:
    """The sort, then the id ascending, so a row never shows on two pages."""
    keys = [] if column is None else [column.asc() if direction == "asc" else column.desc()]
    return [*keys, tiebreak.asc()]


def total_of[K](counts: Mapping[K, int], shown: Iterable[K]) -> int:
    """Rows matching every filter: each row is in exactly one group, so the counts of the groups
    shown add up to the total without another query."""
    wanted = set(shown) or set(counts)
    return sum(count for key, count in counts.items() if key in wanted)
