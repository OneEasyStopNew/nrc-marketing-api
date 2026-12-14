"""Recruitment figures from the recorded totals (NRC-54): what ad spend and ad runs show.

leads, screened and enrolled are the lead, screened and enrolled stage groups, whichever source
wrote them (the recruitment module or a manual import). Totals are summed per campaign code in
SQL; a group of codes (a campaign, a study, a site) adds its distinct codes' totals, so a code
shared by two runs is never counted twice. The counts add up, the days do not: days_reported is
the number of distinct reporting dates across the codes, so two codes with results on the same
date are one day. No recorded day for the codes means NOT_REPORTED with null counts, never
zeros. Cost per enrolled is the spend of the same days (the ad account's
days, as the totals) divided by enrolled, null when nothing is enrolled or no spend is synced.
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final
from uuid import UUID

from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recruitment_results import RecruitmentResult
from app.schemas.ad_spend import RecruitmentFigures, ReportStatus

_CENTS: Final = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class Totals:
    # Recorded totals of one or more campaign codes over some days. The counts add across
    # codes; dates is the set of reporting dates, so a date shared by two codes is one day.

    dates: frozenset[date]
    leads: int
    screened: int
    enrolled: int
    last_recorded_at: datetime

    @property
    def days(self) -> int:
        return len(self.dates)

    @property
    def first_day(self) -> date:
        return min(self.dates)

    @property
    def last_day(self) -> date:
        return max(self.dates)

    def __add__(self, other: Totals) -> Totals:
        return Totals(
            dates=self.dates | other.dates,
            leads=self.leads + other.leads,
            screened=self.screened + other.screened,
            enrolled=self.enrolled + other.enrolled,
            last_recorded_at=max(self.last_recorded_at, other.last_recorded_at),
        )


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENTS, rounding=ROUND_HALF_UP)


async def totals_by_code(
    db: AsyncSession,
    tenant_id: UUID,
    codes: Collection[str],
    window: tuple[date, date] | None,
) -> dict[str, Totals]:
    # Each code's recorded totals over the window's days (every day when window is None).
    if not codes:
        return {}
    where = [RecruitmentResult.tenant_id == tenant_id, RecruitmentResult.campaign_code.in_(codes)]
    if window is not None:
        where.append(RecruitmentResult.result_date.between(*window))
    rows = await db.execute(
        select(
            RecruitmentResult.campaign_code,
            # One row per code and date (unique), so these are the code's distinct dates.
            func.array_agg(RecruitmentResult.result_date).label("dates"),
            # SUM of an integer is bigint in Postgres; kept as one.
            cast(func.sum(RecruitmentResult.lead), BigInteger).label("leads"),
            cast(func.sum(RecruitmentResult.screened), BigInteger).label("screened"),
            cast(func.sum(RecruitmentResult.enrolled), BigInteger).label("enrolled"),
            func.max(RecruitmentResult.recorded_at).label("last_recorded_at"),
        )
        .where(*where)
        .group_by(RecruitmentResult.campaign_code)
    )
    return {
        row.campaign_code: Totals(
            dates=frozenset(row.dates),
            leads=row.leads,
            screened=row.screened,
            enrolled=row.enrolled,
            last_recorded_at=row.last_recorded_at,
        )
        for row in rows
    }


def combined(by_code: Mapping[str, Totals], codes: Iterable[str]) -> Totals | None:
    # The totals of these distinct codes together; None when none of them has any.
    found = [by_code[code] for code in set(codes) if code in by_code]
    if not found:
        return None
    total = found[0]
    for more in found[1:]:
        total += more
    return total


def figures(totals: Totals | None, spend: Decimal | None) -> RecruitmentFigures:
    # What the API shows: NOT_REPORTED without totals, and spend / enrolled when it can.
    if totals is None:
        return RecruitmentFigures(
            status=ReportStatus.NOT_REPORTED,
            leads=None,
            screened=None,
            enrolled=None,
            spend=_cents(spend) if spend is not None else None,
            cost_per_enrolled=None,
            days_reported=0,
            first_day=None,
            last_day=None,
            last_recorded_at=None,
        )
    cost = _cents(spend / totals.enrolled) if spend is not None and totals.enrolled else None
    return RecruitmentFigures(
        status=ReportStatus.REPORTED,
        leads=totals.leads,
        screened=totals.screened,
        enrolled=totals.enrolled,
        spend=_cents(spend) if spend is not None else None,
        cost_per_enrolled=cost,
        days_reported=totals.days,
        first_day=totals.first_day,
        last_day=totals.last_day,
        last_recorded_at=totals.last_recorded_at,
    )
