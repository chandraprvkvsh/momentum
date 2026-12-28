"""Quiet-hours window test, including windows that cross midnight."""

from __future__ import annotations

import re
from datetime import datetime, time

from momentum._core.timeutil.zones import utc_to_local

__all__ = ["in_quiet_hours", "in_quiet_hours_at", "parse_hhmm"]

_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def parse_hhmm(value: str) -> time:
    match = _HHMM.fullmatch(value)
    if match is None:
        raise ValueError(f"expected HH:MM (24 hour), got {value!r}")
    return time(int(match.group(1)), int(match.group(2)))


def _as_time(value: str | time | datetime) -> time:
    if isinstance(value, datetime):
        return value.time().replace(second=0, microsecond=0, tzinfo=None)
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0, tzinfo=None)
    return parse_hhmm(value)


def in_quiet_hours(at: time | datetime, start: str | time, end: str | time) -> bool:
    """True when `at` falls in [start, end). start > end means the window crosses midnight.

    start == end is an empty window, not a 24 hour one.
    """
    moment, begin, finish = _as_time(at), _as_time(start), _as_time(end)
    if begin == finish:
        return False
    if begin < finish:
        return begin <= moment < finish
    return moment >= begin or moment < finish


def in_quiet_hours_at(now_utc: datetime, tz: str, start: str | time, end: str | time) -> bool:
    """Quiet-hours test for an aware instant, evaluated in `tz`."""
    return in_quiet_hours(utc_to_local(now_utc, tz), start, end)
