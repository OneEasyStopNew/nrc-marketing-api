"""Turning a person's local publishing time into the UTC instant the dispatcher uses (NRC-14).

The person picks a wall-clock time and an IANA zone. Around a DST change that time can be
nonexistent (clocks jump forward over it) or ambiguous (clocks fall back and it happens twice).
Neither is guessed: both are refused with a reason, so the person picks an unambiguous time.
All arithmetic is done in UTC (PY-123); the zone rules come from the locked tzdata package.
"""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.errors import ScheduleTimeInvalidError


class ScheduleProblem(StrEnum):
    UNKNOWN_TIMEZONE = "UNKNOWN_TIMEZONE"
    NONEXISTENT_LOCAL_TIME = "NONEXISTENT_LOCAL_TIME"
    AMBIGUOUS_LOCAL_TIME = "AMBIGUOUS_LOCAL_TIME"
    TOO_SOON = "TOO_SOON"
    TOO_FAR = "TOO_FAR"


_MESSAGES = {
    ScheduleProblem.UNKNOWN_TIMEZONE: "Use an IANA time zone name such as America/New_York.",
    ScheduleProblem.NONEXISTENT_LOCAL_TIME: (
        "That time does not exist in this time zone (clocks move forward then). Pick another time."
    ),
    ScheduleProblem.AMBIGUOUS_LOCAL_TIME: (
        "That time happens twice in this time zone (clocks move back then). Pick another time."
    ),
    ScheduleProblem.TOO_SOON: "Schedule the post further ahead, or publish it now.",
    ScheduleProblem.TOO_FAR: "That time is too far ahead to schedule.",
}


def _invalid(problem: ScheduleProblem, **details: object) -> ScheduleTimeInvalidError:
    return ScheduleTimeInvalidError(
        _MESSAGES[problem], details={"reason": problem.value, **details}
    )


def zone_for(name: str) -> ZoneInfo:
    """The IANA zone called `name`.

    Raises:
        ScheduleTimeInvalidError: reason UNKNOWN_TIMEZONE.
    """
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        # ValueError: a malformed key (absolute path, "..").
        raise _invalid(ScheduleProblem.UNKNOWN_TIMEZONE) from None


def resolve_local_time(local: datetime, zone_name: str) -> datetime:
    """The UTC instant of a naive wall-clock `local` time in zone `zone_name`.

    Raises:
        ScheduleTimeInvalidError: reason UNKNOWN_TIMEZONE, NONEXISTENT_LOCAL_TIME or
            AMBIGUOUS_LOCAL_TIME.
    """
    if local.tzinfo is not None:
        raise ValueError("local must be a naive wall-clock time")
    zone = zone_for(zone_name)
    first = local.replace(tzinfo=zone, fold=0)
    second = local.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        # In a gap the round trip lands on another wall time; in an overlap it comes back.
        round_trip = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        if round_trip != local:
            raise _invalid(ScheduleProblem.NONEXISTENT_LOCAL_TIME)
        raise _invalid(
            ScheduleProblem.AMBIGUOUS_LOCAL_TIME,
            candidates_utc=[
                first.astimezone(UTC).isoformat(),
                second.astimezone(UTC).isoformat(),
            ],
        )
    return first.astimezone(UTC)


def check_window(
    dispatch_at: datetime, now: datetime, *, min_lead_seconds: int, max_days: int
) -> None:
    """Refuse a scheduled instant that is too soon or too far ahead of `now` (both aware).

    Raises:
        ScheduleTimeInvalidError: reason TOO_SOON or TOO_FAR.
    """
    lead = dispatch_at.astimezone(UTC) - now.astimezone(UTC)
    if lead < timedelta(seconds=min_lead_seconds):
        raise _invalid(ScheduleProblem.TOO_SOON, min_lead_seconds=min_lead_seconds)
    if lead > timedelta(days=max_days):
        raise _invalid(ScheduleProblem.TOO_FAR, max_days=max_days)
