from __future__ import annotations

from datetime import UTC, datetime, time

import pytest

from momentum.timeutil import quiet


def test_same_day_window() -> None:
    assert quiet.in_quiet_hours(time(13, 0), "12:00", "14:00")
    assert quiet.in_quiet_hours(time(12, 0), "12:00", "14:00")  # start inclusive
    assert not quiet.in_quiet_hours(time(14, 0), "12:00", "14:00")  # end exclusive
    assert not quiet.in_quiet_hours(time(9, 0), "12:00", "14:00")


def test_window_crossing_midnight() -> None:
    for hhmm in ("21:30", "23:59", "00:00", "03:00", "07:59"):
        assert quiet.in_quiet_hours(quiet.parse_hhmm(hhmm), "21:30", "08:00"), hhmm
    for hhmm in ("08:00", "12:00", "21:29"):
        assert not quiet.in_quiet_hours(quiet.parse_hhmm(hhmm), "21:30", "08:00"), hhmm


def test_equal_start_end_is_empty_window() -> None:
    assert not quiet.in_quiet_hours(time(1, 0), "08:00", "08:00")


def test_accepts_datetime_and_time_objects() -> None:
    assert quiet.in_quiet_hours(datetime(2027, 1, 1, 23, 0), time(21, 30), time(8, 0))


def test_in_quiet_hours_at_converts_zone() -> None:
    now = datetime(2027, 1, 15, 2, 0, tzinfo=UTC)  # 03:00 Berlin, 21:00 New York (prev day)
    assert quiet.in_quiet_hours_at(now, "Europe/Berlin", "21:30", "08:00")
    assert not quiet.in_quiet_hours_at(now, "America/New_York", "21:30", "08:00")
    with pytest.raises(ValueError, match="aware"):
        quiet.in_quiet_hours_at(datetime(2027, 1, 15, 2, 0), "UTC", "21:30", "08:00")


@pytest.mark.parametrize("bad", ["", "24:00", "7:5", "08:60", "ab:cd", "08:00:00"])
def test_parse_hhmm_rejects_bad(bad: str) -> None:
    with pytest.raises(ValueError, match="HH:MM"):
        quiet.parse_hhmm(bad)
