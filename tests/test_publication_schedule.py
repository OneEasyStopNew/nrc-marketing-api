# Local publishing times to UTC across DST changes (NRC-14). Pure functions: no database.

from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import ScheduleTimeInvalidError
from app.services.scheduling import check_window, resolve_local_time


def _local(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    # Wall-clock input; the zone is the other argument.
    return datetime(year, month, day, hour, minute)  # noqa: DTZ001


@pytest.mark.parametrize(
    ("local", "zone", "expected"),
    [
        # New York standard time (UTC-5) and daylight time (UTC-4).
        (_local(2027, 1, 15, 9, 30), "America/New_York", datetime(2027, 1, 15, 14, 30, tzinfo=UTC)),
        (_local(2027, 7, 15, 9, 30), "America/New_York", datetime(2027, 7, 15, 13, 30, tzinfo=UTC)),
        # Just after the spring-forward gap: valid, already on the new offset.
        (_local(2027, 3, 14, 3, 0), "America/New_York", datetime(2027, 3, 14, 7, 0, tzinfo=UTC)),
        # India has no DST; UTC is accepted as a zone.
        (_local(2027, 3, 14, 2, 30), "Asia/Kolkata", datetime(2027, 3, 13, 21, 0, tzinfo=UTC)),
        (_local(2027, 3, 14, 2, 30), "UTC", datetime(2027, 3, 14, 2, 30, tzinfo=UTC)),
    ],
)
def test_a_local_time_resolves_to_its_utc_instant(
    local: datetime, zone: str, expected: datetime
) -> None:
    assert resolve_local_time(local, zone) == expected


@pytest.mark.parametrize(
    ("local", "zone"),
    [
        (_local(2027, 3, 14, 2, 30), "America/New_York"),
        (_local(2027, 3, 14, 2, 0), "America/New_York"),
        # Southern hemisphere: Sydney springs forward on the first Sunday of October.
        (_local(2027, 10, 3, 2, 15), "Australia/Sydney"),
        (_local(2027, 3, 28, 1, 30), "Europe/London"),
    ],
)
def test_a_time_skipped_by_a_dst_change_is_refused(local: datetime, zone: str) -> None:
    with pytest.raises(ScheduleTimeInvalidError) as refused:
        resolve_local_time(local, zone)

    assert refused.value.details == {"reason": "NONEXISTENT_LOCAL_TIME"}


def test_a_time_that_happens_twice_is_refused_with_both_candidates() -> None:
    with pytest.raises(ScheduleTimeInvalidError) as refused:
        resolve_local_time(_local(2027, 11, 7, 1, 30), "America/New_York")

    assert refused.value.details == {
        "reason": "AMBIGUOUS_LOCAL_TIME",
        "candidates_utc": ["2027-11-07T05:30:00+00:00", "2027-11-07T06:30:00+00:00"],
    }


@pytest.mark.parametrize("zone", ["Mars/Base", "../../etc/passwd", "", "Not/A/Zone"])
def test_an_unknown_zone_is_refused(zone: str) -> None:
    with pytest.raises(ScheduleTimeInvalidError) as refused:
        resolve_local_time(_local(2027, 1, 15, 9, 30), zone)

    assert refused.value.details == {"reason": "UNKNOWN_TIMEZONE"}


def test_an_aware_time_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="naive"):
        resolve_local_time(datetime(2027, 1, 15, 9, 30, tzinfo=UTC), "UTC")


@pytest.mark.parametrize(
    ("lead", "reason"),
    [
        (timedelta(seconds=119), "TOO_SOON"),
        (timedelta(seconds=-60), "TOO_SOON"),
        (timedelta(days=90, seconds=1), "TOO_FAR"),
    ],
)
def test_the_schedule_window_is_enforced(lead: timedelta, reason: str) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    with pytest.raises(ScheduleTimeInvalidError) as refused:
        check_window(now + lead, now, min_lead_seconds=120, max_days=90)

    assert refused.value.details is not None
    assert refused.value.details["reason"] == reason


@pytest.mark.parametrize("lead", [timedelta(seconds=120), timedelta(days=90)])
def test_times_inside_the_window_are_accepted(lead: timedelta) -> None:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    check_window(now + lead, now, min_lead_seconds=120, max_days=90)
