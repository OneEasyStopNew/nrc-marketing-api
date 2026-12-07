"""The monthly ad spend cap of a study (NRC-52): what a run could spend at most in a month.

Formula (docs/ads.md, "Monthly cap"). Months are calendar months in UTC. For each month a run
overlaps, its worst case is:

- lifetime budget L: L in full (Meta may spend all of it inside any part of the run);
- daily budget D: ceil(D x days x 5/4), where days = ceil(overlap / 24 h) + 1. Meta may spend up
  to 25% over a daily budget on a given day, and its days are in the ad account's time zone, so
  one extra day covers a run's edges not lining up with UTC midnight.

A study's runs that can still spend (everything except a FAILED run with no ad set on Meta),
paused ones included because they can be resumed, are added up per month with the new or
changed budget. Any month over the cap refuses the budget. Spend already reported by Meta
(NRC-54) is not used: the check is on committed budgets, so it holds before any spend sync.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from app.models.ad_runs import BudgetType

# Meta may spend up to 25% over a daily budget on one day.
OVERDELIVERY_NUMERATOR: Final = 5
OVERDELIVERY_DENOMINATOR: Final = 4
_DAY_SECONDS: Final = 86_400


@dataclass(frozen=True, slots=True)
class RunBudget:
    budget_type: BudgetType
    amount: int
    start_at: datetime
    end_at: datetime


@dataclass(frozen=True, slots=True)
class CapBreach:
    month: str
    cap: int
    committed: int
    requested: int


def _month_start(moment: datetime) -> datetime:
    utc = moment.astimezone(UTC)
    return datetime(utc.year, utc.month, 1, tzinfo=UTC)


def _next_month(month: datetime) -> datetime:
    return datetime(month.year + month.month // 12, month.month % 12 + 1, 1, tzinfo=UTC)


def months_touched(start_at: datetime, end_at: datetime) -> list[datetime]:
    """First instants (UTC) of the calendar months [start_at, end_at) overlaps."""
    months: list[datetime] = []
    month = _month_start(start_at)
    while month < end_at:
        months.append(month)
        month = _next_month(month)
    return months


def worst_case_in_month(run: RunBudget, month: datetime) -> int:
    """The most this run could spend in the UTC calendar month starting at month."""
    begin = max(run.start_at, month)
    end = min(run.end_at, _next_month(month))
    if end <= begin:
        return 0
    if run.budget_type is BudgetType.LIFETIME:
        return run.amount
    seconds = int((end - begin) / timedelta(seconds=1))
    days = -(-seconds // _DAY_SECONDS) + 1
    # Integer ceiling of amount x days x 5/4 (PY-09: no floats for money).
    return -(-run.amount * days * OVERDELIVERY_NUMERATOR // OVERDELIVERY_DENOMINATOR)


def cap_breach(cap: int, others: Iterable[RunBudget], candidate: RunBudget) -> CapBreach | None:
    """The first month where the candidate plus the other runs could exceed cap, or None."""
    existing = list(others)
    for month in months_touched(candidate.start_at, candidate.end_at):
        committed = sum(worst_case_in_month(run, month) for run in existing)
        requested = worst_case_in_month(candidate, month)
        if committed + requested > cap:
            return CapBreach(
                month=f"{month.year:04d}-{month.month:02d}",
                cap=cap,
                committed=committed,
                requested=requested,
            )
    return None
