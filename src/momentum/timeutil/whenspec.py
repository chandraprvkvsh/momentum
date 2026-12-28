"""resolve_when: turn an LLM-extracted WhenSpec into a concrete time, or an Ambiguity.

The model never supplies computed timestamps; every date, weekday, month and offset is
worked out here from `now_utc` and the caller's zone. Pure function.

Rules (PLAN sections 3.3 and 4.2, plus the review changes):
- "today" is the local calendar date in the zone, so 23:50 "tomorrow at 9" is the next
  calendar day and 00:10 "tonight at 11" is the same calendar day.
- weekday/this: the first matching weekday on or after today; today only counts while the
  given time is still ahead (as for monthday). A part of day that has begun ("Friday afternoon" said on
  Friday at 14:05) may mean now or next week, so an Ambiguity with both dates is returned.
- weekday/next: the first matching weekday strictly after today. If that is under 7 days
  away it is ambiguous ("this coming one" or the one after), so an Ambiguity with both
  dates is returned; exactly 7 days away is unambiguous.
- month/unclear: two candidates, the day before the month starts and the last day of it
  ("by March" = 28 Feb or 31 Mar). Once the first of the two has passed, only the last day is
  left, so there is nothing to ask.
- monthday: the next occurrence of that day of month; a day that does not exist in the
  month is clamped to its last day with `clamped=True`.
- A date with neither a time nor a part of day resolves to 00:00 with `date_only=True`.
- Wall times in a DST gap are shifted forward and flagged `dst_adjusted`.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, time, timedelta

from momentum.interfaces import Ambiguity, Prefs, ResolvedTime, WhenSpec
from momentum.timeutil.zones import InvalidZoneError, local_to_utc, utc_to_local, validate_zone

__all__ = ["DEFAULT_PART_OF_DAY", "WhenSpecError", "resolve_when"]

DEFAULT_PART_OF_DAY = {
    "morning": "09:00",
    "afternoon": "14:00",
    "evening": "19:00",
    "tonight": "20:00",
    "night": "22:00",
}
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_MAX_DAYS = 3650


class WhenSpecError(ValueError):
    """The WhenSpec is malformed or not resolvable."""


def _parse_time(text: str) -> time:
    match = _HHMM.fullmatch(text)
    if match is None:
        raise WhenSpecError(f"time must be HH:MM, got {text!r}")
    return time(int(match.group(1)), int(match.group(2)))


def _wall_time(spec: WhenSpec, prefs: Prefs) -> time | None:
    """Explicit time wins over part of day; None when neither is given."""
    if spec.time is not None:
        return _parse_time(spec.time)
    if spec.part_of_day is not None:
        text = prefs.part_of_day_times.get(spec.part_of_day) or DEFAULT_PART_OF_DAY.get(spec.part_of_day)
        if text is None:
            raise WhenSpecError(f"unknown part of day: {spec.part_of_day!r}")
        return _parse_time(text)
    return None


def _place(day: date, wall: time | None, zone_name: str, *, clamped: bool = False) -> ResolvedTime:
    local = datetime.combine(day, wall or time(0, 0))
    res = local_to_utc(local, zone_name)
    return ResolvedTime(
        local=res.local,
        tz=zone_name,
        utc=res.utc,
        dst_adjusted=res.dst_adjusted,
        date_only=wall is None,
        clamped=clamped,
    )


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _check_year(year: int) -> int:
    if not 1900 <= year <= 2200:
        raise WhenSpecError(f"year out of range: {year}")
    return year


def _resolve_date(spec: WhenSpec, zone: str, prefs: Prefs) -> ResolvedTime:
    if spec.date is None:
        raise WhenSpecError("date spec needs `date`")
    try:
        day = date.fromisoformat(spec.date)
    except ValueError as exc:
        raise WhenSpecError(f"bad date: {spec.date!r}") from exc
    return _place(day, _wall_time(spec, prefs), zone)


def _resolve_relative_day(spec: WhenSpec, today: date, zone: str, prefs: Prefs) -> ResolvedTime:
    if not 0 <= spec.days <= _MAX_DAYS:
        raise WhenSpecError(f"relative_day days out of range: {spec.days}")
    return _place(today + timedelta(days=spec.days), _wall_time(spec, prefs), zone)


def _resolve_weekday(spec: WhenSpec, now_local: datetime, zone: str, prefs: Prefs) -> ResolvedTime | Ambiguity:
    if spec.weekday is None or not 0 <= spec.weekday <= 6:
        raise WhenSpecError("weekday spec needs weekday 0 (Monday) to 6 (Sunday)")
    wall = _wall_time(spec, prefs)
    today = now_local.date()
    if spec.which == "next":
        ahead = (spec.weekday - today.weekday() - 1) % 7 + 1  # 1..7, strictly after today
        first = today + timedelta(days=ahead)
        if ahead < 7:
            return Ambiguity(
                reason="'next' could mean the coming one or the one after",
                candidates=(first, first + timedelta(days=7)),
            )
        return _place(first, wall, zone)
    ahead = (spec.weekday - today.weekday()) % 7  # 0..6, today counts
    if ahead == 0 and wall is not None and wall <= now_local.time():
        if spec.time is None:  # only a part of day, which may still be running
            return Ambiguity(
                reason="that part of today has begun: today or a week from now",
                candidates=(today, today + timedelta(days=7)),
            )
        ahead = 7
    return _place(today + timedelta(days=ahead), wall, zone)


def _resolve_month(spec: WhenSpec, today: date, zone: str, prefs: Prefs) -> ResolvedTime | Ambiguity:
    if spec.month is None or not 1 <= spec.month <= 12:
        raise WhenSpecError("month spec needs month 1-12")
    if spec.edge is None:
        raise WhenSpecError("month spec needs edge start|end|unclear")
    if spec.year is not None:
        year = _check_year(spec.year)
    else:
        year = today.year
        # still ahead this year? (the month's last day is today or later)
        if _month_end(year, spec.month) < today or (spec.edge == "start" and date(year, spec.month, 1) < today):
            year += 1
    first = date(year, spec.month, 1)
    last = _month_end(year, spec.month)
    before = first - timedelta(days=1)
    if spec.edge == "unclear" and not before < today <= last:
        return Ambiguity(
            reason="'by <month>' could mean the start or the end of the month",
            candidates=(before, last),
        )
    return _place(first if spec.edge == "start" else last, _wall_time(spec, prefs), zone)


def _resolve_monthday(spec: WhenSpec, now_local: datetime, zone: str, prefs: Prefs) -> ResolvedTime:
    if spec.day is None or not 1 <= spec.day <= 31:
        raise WhenSpecError("monthday spec needs day 1-31")
    wall = _wall_time(spec, prefs)
    today = now_local.date()
    year, month = today.year, today.month
    for _ in range(14):
        length = calendar.monthrange(year, month)[1]
        clamped = spec.day > length
        candidate = date(year, month, min(spec.day, length))
        if candidate > today:
            return _place(candidate, wall, zone, clamped=clamped)
        if candidate == today and not clamped and (wall is None or wall > now_local.time()):
            return _place(candidate, wall, zone)
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    raise WhenSpecError("could not resolve day of month")  # pragma: no cover - unreachable


def _resolve_offset(spec: WhenSpec, now_utc: datetime, zone: str) -> ResolvedTime:
    if min(spec.days, spec.hours, spec.minutes) < 0:
        raise WhenSpecError("offset must not be negative")
    delta = timedelta(days=spec.days, hours=spec.hours, minutes=spec.minutes)
    if delta == timedelta(0):
        raise WhenSpecError("offset is empty")
    if delta > timedelta(days=_MAX_DAYS):
        raise WhenSpecError("offset too large")
    target = now_utc + delta
    return ResolvedTime(local=utc_to_local(target, zone), tz=zone, utc=target)


def resolve_when(spec: WhenSpec, now_utc: datetime, tz: str, prefs: Prefs) -> ResolvedTime | Ambiguity:
    """Resolve `spec` relative to `now_utc` in zone `tz` (or `spec.tz` when given)."""
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise WhenSpecError("now_utc must be timezone-aware")
    zone_name = spec.tz if spec.tz is not None else tz
    try:
        validate_zone(zone_name)
    except InvalidZoneError as exc:
        raise WhenSpecError(str(exc)) from exc
    now_local = utc_to_local(now_utc, zone_name)
    today = now_local.date()

    if spec.type == "date":
        return _resolve_date(spec, zone_name, prefs)
    if spec.type == "relative_day":
        return _resolve_relative_day(spec, today, zone_name, prefs)
    if spec.type == "weekday":
        return _resolve_weekday(spec, now_local, zone_name, prefs)
    if spec.type == "month":
        return _resolve_month(spec, today, zone_name, prefs)
    if spec.type == "monthday":
        return _resolve_monthday(spec, now_local, zone_name, prefs)
    if spec.type == "offset":
        return _resolve_offset(spec, now_utc, zone_name)
    raise WhenSpecError(f"unknown WhenSpec type: {spec.type!r}")
