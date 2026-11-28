"""Model WhenSpec -> domain WhenSpec -> resolve_when (P1): the P2 output feeds the time core unchanged."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import TypeAdapter

from momentum.interfaces import Ambiguity, Prefs, ResolvedTime
from momentum.llm import schemas
from momentum.llm.schemas import WhenSpec
from momentum.timeutil.recurrence import occurrences
from momentum.timeutil.zones import local_to_utc

ADAPTER = TypeAdapter(WhenSpec)
LONDON = "Europe/London"


def resolve(spec: dict[str, Any], now_local: str, tz: str = LONDON) -> ResolvedTime | Ambiguity:
    from momentum.timeutil.whenspec import resolve_when

    domain = schemas.to_when_spec(ADAPTER.validate_python(spec))
    return resolve_when(domain, local_to_utc(datetime.fromisoformat(now_local), tz).utc, tz, Prefs())


def test_monthday_resolution_and_clamping() -> None:
    """The 30th resolves to the next 30th; in February it is clamped to the last day with clamped=true."""
    res = resolve({"type": "monthday", "day": 30}, "2026-11-27T10:00")
    assert isinstance(res, ResolvedTime) and res.local.date() == date(2026, 11, 30) and not res.clamped
    feb = resolve({"type": "monthday", "day": 30}, "2027-02-10T10:00")
    assert isinstance(feb, ResolvedTime) and feb.local.date() == date(2027, 2, 28) and feb.clamped
    thirty_first = resolve({"type": "monthday", "day": 31}, "2027-04-10T10:00")
    assert (
        isinstance(thirty_first, ResolvedTime)
        and thirty_first.local.date() == date(2027, 4, 30)
        and thirty_first.clamped
    )


def test_relative_day_forms_resolve_from_the_local_calendar_day() -> None:
    tonight = resolve(
        {"type": "relative_day", "days": 0, "time": "23:55", "part_of_day": "tonight"}, "2026-11-27T23:50"
    )
    assert isinstance(tonight, ResolvedTime) and tonight.local == datetime(2026, 11, 27, 23, 55)
    tomorrow = resolve({"type": "relative_day", "days": 1, "time": "00:05"}, "2026-11-28T00:10")
    assert isinstance(tomorrow, ResolvedTime) and tomorrow.local == datetime(2026, 11, 29, 0, 5)
    morning = resolve({"type": "relative_day", "days": 1, "part_of_day": "morning"}, "2026-11-27T10:00")
    assert isinstance(morning, ResolvedTime) and morning.local == datetime(2026, 11, 28, 9, 0)


def test_weekday_next_inside_a_week_is_ambiguous_and_this_is_not() -> None:
    nxt = resolve({"type": "weekday", "weekday": "tuesday", "which": "next", "time": "08:00"}, "2026-11-27T10:00")
    assert isinstance(nxt, Ambiguity)
    this = resolve({"type": "weekday", "weekday": "tuesday", "which": "this", "time": "08:00"}, "2026-11-27T10:00")
    assert isinstance(this, ResolvedTime) and this.local == datetime(2026, 12, 1, 8, 0)


def test_fixed_zone_item_keeps_its_zone() -> None:
    res = resolve(
        {"type": "weekday", "weekday": "friday", "which": "this", "time": "10:00", "tz": "America/New_York"},
        "2026-11-25T10:00",
    )
    assert (
        isinstance(res, ResolvedTime)
        and res.tz == "America/New_York"
        and res.utc == datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    )


def test_month_end_is_an_ambiguity_with_two_candidates() -> None:
    res = resolve({"type": "month", "month": 3, "edge": "unclear"}, "2026-11-27T10:00")
    assert isinstance(res, Ambiguity) and len(res.candidates) == 2


def test_recurspec_converts_and_expands() -> None:
    from momentum.llm.schemas import RecurSpec
    from momentum.timeutil.recurrence import dtstart_for, spec_to_rrule

    spec = TypeAdapter(RecurSpec).validate_python(
        {"freq": "monthly", "interval": 1, "byweekday": [], "bymonthday": -1, "time": "09:00"}
    )
    domain = schemas.to_recur_spec(spec)
    rule = spec_to_rrule(domain)
    assert "BYMONTHDAY=-1" in rule
    start = dtstart_for(domain, date(2027, 1, 10), Prefs())
    first = [o.local.date() for o in itertools.islice(occurrences(rule, start, LONDON), 3)]
    assert first == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "monthday", "day": 31, "month": 12},
        {"type": "offset", "days": 0, "hours": 0, "minutes": 0, "month": "december"},
    ],
)
def test_hybrids_never_reach_the_resolver(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"validation error|Extra"):
        ADAPTER.validate_python(bad)
