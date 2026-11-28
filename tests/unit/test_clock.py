from datetime import UTC, datetime, timedelta

import pytest

from momentum.clock import Clock, FakeClock, SystemClock


def test_fake_clock_starts_where_told_and_advances() -> None:
    clock = FakeClock(datetime(2027, 3, 14, 6, 0, tzinfo=UTC))
    assert clock.now_utc() == datetime(2027, 3, 14, 6, 0, tzinfo=UTC)
    clock.advance(timedelta(hours=8))
    assert clock.now_utc() == datetime(2027, 3, 14, 14, 0, tzinfo=UTC)
    clock.advance(30)  # seconds
    assert clock.now_utc() == datetime(2027, 3, 14, 14, 0, 30, tzinfo=UTC)


def test_fake_clock_set_and_no_going_backwards_by_accident() -> None:
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    clock.set(datetime(2027, 6, 1, 12, tzinfo=UTC))
    assert clock.now_utc() == datetime(2027, 6, 1, 12, tzinfo=UTC)
    with pytest.raises(ValueError):
        clock.advance(-1)


def test_fake_clock_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError):
        FakeClock(datetime(2027, 1, 1))
    clock = FakeClock(datetime(2027, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError):
        clock.set(datetime(2027, 1, 2))


def test_fake_clock_normalises_to_utc() -> None:
    from zoneinfo import ZoneInfo

    clock = FakeClock(datetime(2027, 1, 1, 9, tzinfo=ZoneInfo("Asia/Kolkata")))
    assert clock.now_utc().utcoffset() == timedelta(0)
    assert clock.now_utc() == datetime(2027, 1, 1, 3, 30, tzinfo=UTC)


def test_system_clock_is_aware_utc_and_both_satisfy_protocol() -> None:
    now = SystemClock().now_utc()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert isinstance(SystemClock(), Clock)
    assert isinstance(FakeClock(datetime(2027, 1, 1, tzinfo=UTC)), Clock)
