"""resolve_when: every WhenSpec form, edges, ambiguities."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from momentum.interfaces import Ambiguity, Prefs, ResolvedTime, WhenSpec
from momentum.timeutil.whenspec import WhenSpecError, resolve_when
from momentum.timeutil.zones import local_to_utc

PREFS = Prefs()
NY = "America/New_York"


def now_at(local: str, tz: str = NY) -> datetime:
    return local_to_utc(datetime.fromisoformat(local), tz).utc


def ok(spec: WhenSpec, now: datetime, tz: str = NY, prefs: Prefs = PREFS) -> ResolvedTime:
    res = resolve_when(spec, now, tz, prefs)
    assert isinstance(res, ResolvedTime), res
    return res


def amb(spec: WhenSpec, now: datetime, tz: str = NY) -> Ambiguity:
    res = resolve_when(spec, now, tz, PREFS)
    assert isinstance(res, Ambiguity), res
    return res


# ------------------------------------------------------------------ date
def test_date_with_time_part_of_day_and_none() -> None:
    now = now_at("2026-11-27T10:00")
    r = ok(WhenSpec(type="date", date="2026-12-15", time="17:00"), now)
    assert r.local == datetime(2026, 12, 15, 17, 0)
    assert r.utc == datetime(2026, 12, 15, 22, 0, tzinfo=UTC)
    assert not r.date_only
    assert ok(WhenSpec(type="date", date="2026-12-15", part_of_day="afternoon"), now).local.hour == 14
    d = ok(WhenSpec(type="date", date="2026-12-15"), now)
    assert d.date_only and d.local == datetime(2026, 12, 15, 0, 0)


def test_time_wins_over_part_of_day() -> None:
    r = ok(WhenSpec(type="date", date="2026-12-15", time="08:15", part_of_day="evening"), now_at("2026-11-27T10:00"))
    assert r.local.hour == 8 and r.local.minute == 15


@pytest.mark.parametrize(
    ("pod", "hhmm"),
    [("morning", "09:00"), ("afternoon", "14:00"), ("evening", "19:00"), ("tonight", "20:00"), ("night", "22:00")],
)
def test_part_of_day_defaults(pod: str, hhmm: str) -> None:
    r = ok(WhenSpec(type="date", date="2026-12-15", part_of_day=pod), now_at("2026-11-27T10:00"))  # type: ignore[arg-type]
    assert r.local.strftime("%H:%M") == hhmm


def test_part_of_day_configurable_and_missing_key_falls_back() -> None:
    prefs = Prefs(part_of_day_times={"morning": "07:30"})
    now = now_at("2026-11-27T10:00")
    assert ok(WhenSpec(type="date", date="2026-12-15", part_of_day="morning"), now, prefs=prefs).local.hour == 7
    assert ok(WhenSpec(type="date", date="2026-12-15", part_of_day="tonight"), now, prefs=prefs).local.hour == 20


def test_date_errors() -> None:
    now = now_at("2026-11-27T10:00")
    for spec in (
        WhenSpec(type="date"),
        WhenSpec(type="date", date="2026-13-40"),
        WhenSpec(type="date", date="2026-12-15", time="25:00"),
        WhenSpec(type="date", date="2026-12-15", time="9am"),
    ):
        with pytest.raises(WhenSpecError):
            resolve_when(spec, now, NY, PREFS)


def test_naive_now_rejected_and_bad_zone_rejected() -> None:
    with pytest.raises(WhenSpecError):
        resolve_when(WhenSpec(type="offset", hours=1), datetime(2026, 1, 1), NY, PREFS)
    with pytest.raises(WhenSpecError):
        resolve_when(WhenSpec(type="offset", hours=1), now_at("2026-11-27T10:00"), "Mars/Base", PREFS)
    with pytest.raises(WhenSpecError):
        resolve_when(WhenSpec(type="offset", hours=1, tz="Mars/Base"), now_at("2026-11-27T10:00"), NY, PREFS)


def test_spec_tz_overrides_caller_zone() -> None:
    now = now_at("2026-11-27T10:00")
    r = ok(WhenSpec(type="date", date="2027-01-15", time="10:00", tz="Europe/Berlin"), now, tz=NY)
    assert r.tz == "Europe/Berlin"
    assert r.utc == datetime(2027, 1, 15, 9, 0, tzinfo=UTC)


def test_gap_time_is_shifted_and_flagged() -> None:
    now = now_at("2027-03-01T10:00")
    r = ok(WhenSpec(type="date", date="2027-03-14", time="02:30"), now)
    assert r.dst_adjusted
    assert r.local == datetime(2027, 3, 14, 3, 30)
    assert r.utc == datetime(2027, 3, 14, 7, 30, tzinfo=UTC)


# ------------------------------------------------------------------ offset
def test_offset() -> None:
    now = now_at("2026-11-27T10:00")
    r = ok(WhenSpec(type="offset", days=1, hours=2, minutes=30), now)
    assert r.utc == now.replace(day=28, hour=now.hour + 2, minute=30)
    assert r.local == datetime(2026, 11, 28, 12, 30)
    assert not r.date_only


def test_offset_must_be_forward_and_bounded() -> None:
    now = now_at("2026-11-27T10:00")
    for spec in (
        WhenSpec(type="offset", days=-1),
        WhenSpec(type="offset", days=100000),
        WhenSpec(type="offset"),
    ):
        with pytest.raises(WhenSpecError):
            resolve_when(spec, now, NY, PREFS)


# ------------------------------------------------------------------ relative_day
def test_relative_day_basic() -> None:
    now = now_at("2026-11-27T10:00")  # Friday
    assert ok(WhenSpec(type="relative_day", days=0, time="18:00"), now).local == datetime(2026, 11, 27, 18, 0)
    assert ok(WhenSpec(type="relative_day", days=1, part_of_day="morning"), now).local == datetime(2026, 11, 28, 9, 0)
    assert ok(WhenSpec(type="relative_day", days=3), now).date_only


def test_relative_day_midnight_edges_scenario_35() -> None:
    # 23:50 "tomorrow at 9" -> next calendar day 09:00
    r = ok(WhenSpec(type="relative_day", days=1, time="09:00"), now_at("2026-11-27T23:50"))
    assert r.local == datetime(2026, 11, 28, 9, 0)
    # 00:10 "tonight at 11" -> same calendar day 23:00
    r = ok(WhenSpec(type="relative_day", days=0, part_of_day="tonight", time="23:00"), now_at("2026-11-28T00:10"))
    assert r.local == datetime(2026, 11, 28, 23, 0)
    # tonight with no explicit time -> 20:00 same day
    r = ok(WhenSpec(type="relative_day", days=0, part_of_day="tonight"), now_at("2026-11-28T00:10"))
    assert r.local == datetime(2026, 11, 28, 20, 0)


def test_relative_day_uses_zone_of_the_user_not_utc() -> None:
    # 2026-11-28T04:50Z is still 27 Nov 23:50 in New York
    now = datetime(2026, 11, 28, 4, 50, tzinfo=UTC)
    assert ok(WhenSpec(type="relative_day", days=0, time="08:00"), now).local.date() == date(2026, 11, 27)
    assert ok(WhenSpec(type="relative_day", days=0, time="08:00"), now, tz="Asia/Kolkata").local.date() == date(
        2026, 11, 28
    )


def test_relative_day_bounds() -> None:
    now = now_at("2026-11-27T10:00")
    for d in (-1, 4000):
        with pytest.raises(WhenSpecError):
            resolve_when(WhenSpec(type="relative_day", days=d), now, NY, PREFS)


# ------------------------------------------------------------------ weekday
def test_weekday_this() -> None:
    now = now_at("2026-11-27T10:00")  # Friday (weekday 4)
    assert ok(WhenSpec(type="weekday", weekday=4, which="this", time="18:00"), now).local.date() == date(2026, 11, 27)
    assert ok(WhenSpec(type="weekday", weekday=5, which="this"), now).local.date() == date(2026, 11, 28)
    assert ok(WhenSpec(type="weekday", weekday=0, which="this"), now).local.date() == date(2026, 11, 30)
    assert ok(WhenSpec(type="weekday", weekday=3, which=None), now).local.date() == date(2026, 12, 3)


def test_weekday_today_with_the_time_passed_is_next_week() -> None:
    now = now_at("2026-11-27T10:00")  # Friday
    for passed in ("09:00", "10:00"):
        r = ok(WhenSpec(type="weekday", weekday=4, which="this", time=passed), now)
        assert r.local.date() == date(2026, 12, 4)
    assert ok(WhenSpec(type="weekday", weekday=4, which="this", time="10:01"), now).local.date() == date(2026, 11, 27)
    assert ok(WhenSpec(type="weekday", weekday=4, which="this"), now).local.date() == date(2026, 11, 27)


def test_weekday_today_in_a_part_of_day_that_has_begun_is_asked() -> None:
    friday_afternoon = WhenSpec(type="weekday", weekday=4, which="this", part_of_day="afternoon")
    both = (date(2026, 11, 27), date(2026, 12, 4))
    assert amb(friday_afternoon, now_at("2026-11-27T14:05")).candidates == both
    r = ok(friday_afternoon, now_at("2026-11-27T13:59"))
    assert r.local == datetime(2026, 11, 27, 14, 0)
    exact = WhenSpec(type="weekday", weekday=4, which="this", time="14:00", part_of_day="afternoon")
    assert ok(exact, now_at("2026-11-27T14:05")).local.date() == date(2026, 12, 4)


def test_weekday_next_under_a_week_is_ambiguous() -> None:
    now = now_at("2026-11-27T10:00")  # Friday
    a = amb(WhenSpec(type="weekday", weekday=0, which="next"), now)  # Monday: 3 days away
    assert a.candidates == (date(2026, 11, 30), date(2026, 12, 7))
    a = amb(WhenSpec(type="weekday", weekday=5, which="next"), now)  # Saturday: 1 day away
    assert a.candidates == (date(2026, 11, 28), date(2026, 12, 5))


def test_weekday_next_same_weekday_is_a_week_later() -> None:
    now = now_at("2026-11-27T10:00")  # Friday
    r = ok(WhenSpec(type="weekday", weekday=4, which="next", time="09:30"), now)
    assert r.local == datetime(2026, 12, 4, 9, 30)


def test_weekday_validation() -> None:
    now = now_at("2026-11-27T10:00")
    for spec in (WhenSpec(type="weekday"), WhenSpec(type="weekday", weekday=7), WhenSpec(type="weekday", weekday=-1)):
        with pytest.raises(WhenSpecError):
            resolve_when(spec, now, NY, PREFS)


# ------------------------------------------------------------------ month
def test_month_edges_and_scenario_34() -> None:
    now = now_at("2026-11-27T10:00")
    a = amb(WhenSpec(type="month", month=3, edge="unclear"), now)
    assert a.candidates == (date(2027, 2, 28), date(2027, 3, 31))
    r = ok(WhenSpec(type="month", month=3, edge="end"), now)
    assert r.local == datetime(2027, 3, 31, 0, 0) and r.date_only
    r = ok(WhenSpec(type="month", month=3, edge="start"), now)
    assert r.local.date() == date(2027, 3, 1)


def test_month_end_february_and_leap_year() -> None:
    now = now_at("2026-11-27T10:00")
    assert ok(WhenSpec(type="month", month=2, edge="end"), now).local.date() == date(2027, 2, 28)
    assert ok(WhenSpec(type="month", month=2, year=2028, edge="end"), now).local.date() == date(2028, 2, 29)
    a = amb(WhenSpec(type="month", month=3, year=2028, edge="unclear"), now)
    assert a.candidates == (date(2028, 2, 29), date(2028, 3, 31))


def test_month_current_and_explicit_year() -> None:
    now = now_at("2026-11-27T10:00")
    assert ok(WhenSpec(type="month", month=11, edge="end"), now).local.date() == date(2026, 11, 30)
    # the start of the current month is in the past, so the next one is meant
    assert ok(WhenSpec(type="month", month=11, edge="start"), now).local.date() == date(2027, 11, 1)
    assert ok(WhenSpec(type="month", month=1, edge="end"), now).local.date() == date(2027, 1, 31)
    assert ok(WhenSpec(type="month", month=6, year=2029, edge="start"), now).local.date() == date(2029, 6, 1)
    assert ok(WhenSpec(type="month", month=12, edge="end"), now).local.date() == date(2026, 12, 31)


def test_by_the_month_in_progress_never_offers_a_past_date() -> None:
    by_march = WhenSpec(type="month", month=3, edge="unclear")
    for day in ("2027-03-01", "2027-03-10", "2027-03-31"):
        assert ok(by_march, now_at(f"{day}T10:00")).local.date() == date(2027, 3, 31)
    assert amb(by_march, now_at("2027-02-28T10:00")).candidates == (date(2027, 2, 28), date(2027, 3, 31))
    assert amb(by_march, now_at("2027-04-01T10:00")).candidates == (date(2028, 2, 29), date(2028, 3, 31))


def test_month_validation() -> None:
    now = now_at("2026-11-27T10:00")
    for spec in (
        WhenSpec(type="month"),
        WhenSpec(type="month", month=13, edge="end"),
        WhenSpec(type="month", month=3),
        WhenSpec(type="month", month=3, edge="end", year=1800),
    ):
        with pytest.raises(WhenSpecError):
            resolve_when(spec, now, NY, PREFS)


def test_month_with_time_part() -> None:
    r = ok(WhenSpec(type="month", month=12, edge="end", time="17:00"), now_at("2026-11-27T10:00"))
    assert r.local == datetime(2026, 12, 31, 17, 0) and not r.date_only


# ------------------------------------------------------------------ monthday
def test_monthday_this_month_next_month_and_today() -> None:
    now = now_at("2026-11-27T10:00")
    assert ok(WhenSpec(type="monthday", day=30), now).local.date() == date(2026, 11, 30)
    assert ok(WhenSpec(type="monthday", day=14), now).local.date() == date(2026, 12, 14)
    # today, no time given -> today
    assert ok(WhenSpec(type="monthday", day=27), now).local.date() == date(2026, 11, 27)
    # today and the time has not passed -> today
    assert ok(WhenSpec(type="monthday", day=27, time="18:00"), now).local.date() == date(2026, 11, 27)
    # today but the time has passed -> next month
    assert ok(WhenSpec(type="monthday", day=27, time="09:00"), now).local.date() == date(2026, 12, 27)


def test_monthday_year_rollover() -> None:
    now = now_at("2026-12-20T10:00")
    assert ok(WhenSpec(type="monthday", day=5, time="10:40"), now).local == datetime(2027, 1, 5, 10, 40)


def test_monthday_clamped_to_last_day() -> None:
    # 'the 30th' while in February 2027 (28 days)
    now = now_at("2027-02-10T10:00")
    r = ok(WhenSpec(type="monthday", day=30), now)
    assert r.local.date() == date(2027, 2, 28) and r.clamped
    # leap year
    r = ok(WhenSpec(type="monthday", day=31), now_at("2028-02-10T10:00"))
    assert r.local.date() == date(2028, 2, 29) and r.clamped
    # 31st in a 30-day month
    r = ok(WhenSpec(type="monthday", day=31), now_at("2026-11-10T10:00"))
    assert r.local.date() == date(2026, 11, 30) and r.clamped
    # not clamped when the day exists
    assert not ok(WhenSpec(type="monthday", day=30), now_at("2026-11-10T10:00")).clamped


def test_monthday_clamped_today_rolls_to_next_month() -> None:
    # On Feb 28 'the 30th' must not collapse onto today; it means 30 March.
    r = ok(WhenSpec(type="monthday", day=30), now_at("2027-02-28T10:00"))
    assert r.local.date() == date(2027, 3, 30) and not r.clamped


def test_monthday_next_month_can_clamp() -> None:
    # Jan 31 20:00, 'the 31st at 9' has passed -> next month has no 31st -> Feb 28, clamped
    r = ok(WhenSpec(type="monthday", day=31, time="09:00"), now_at("2027-01-31T20:00"))
    assert r.local == datetime(2027, 2, 28, 9, 0) and r.clamped


def test_monthday_validation() -> None:
    now = now_at("2026-11-27T10:00")
    for d in (None, 0, 32, -1):
        with pytest.raises(WhenSpecError):
            resolve_when(WhenSpec(type="monthday", day=d), now, NY, PREFS)


def test_unknown_type_rejected() -> None:
    with pytest.raises(WhenSpecError):
        resolve_when(WhenSpec(type="timestamp"), now_at("2026-11-27T10:00"), NY, PREFS)  # type: ignore[arg-type]


def test_unknown_part_of_day_rejected() -> None:
    spec = WhenSpec(type="date", date="2026-12-15", part_of_day="brunch")  # type: ignore[arg-type]
    with pytest.raises(WhenSpecError):
        resolve_when(spec, now_at("2026-11-27T10:00"), NY, PREFS)
