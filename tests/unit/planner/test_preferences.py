"""P13: accepted preferences reach the planner as extra availability windows (`planner/preferences.py`)."""

from __future__ import annotations

from datetime import UTC, datetime, time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from planner_helpers import avail

from momentum.interfaces import AvailabilityWindow, PlanTask
from momentum.planner import preferences
from momentum.planner.placement import place
from momentum.timeutil.zones import utc_to_local

CASES = [
    ("Europe/London", datetime(2026, 11, 30, 5, 0, tzinfo=UTC)),
    ("America/New_York", datetime(2027, 3, 12, 8, 0, tzinfo=UTC)),  # the spring-forward weekend
    ("America/New_York", datetime(2026, 10, 30, 8, 0, tzinfo=UTC)),  # the fall-back weekend
]


def test_no_preferences_changes_nothing() -> None:
    base = tuple(avail("08:00", "18:00"))
    assert preferences.apply(base, {}) == base
    assert preferences.apply(base, {"unrelated": "x"}) == base


def test_a_limit_adds_one_unavailable_window_per_weekday() -> None:
    base = tuple(avail("06:00", "20:00"))
    out = preferences.apply(base, {"no_tasks_before": "10:00", "no_tasks_after": "18:30"})
    extra = out[len(base) :]
    assert out[: len(base)] == base and len(extra) == 14
    assert {w.kind for w in extra} == {"unavailable"}
    assert AvailabilityWindow(0, time(0, 0), time(10, 0), "unavailable") in extra
    assert AvailabilityWindow(6, time(18, 30), time(0, 0), "unavailable") in extra


def test_with_no_free_time_known_the_preferences_are_not_applied() -> None:
    assert preferences.apply((), {"no_tasks_before": "10:00"}) == ()
    only_negative = tuple(avail("08:00", "09:00", kind="unavailable"))
    assert preferences.apply(only_negative, {"no_tasks_before": "10:00"}) == only_negative


@pytest.mark.parametrize("bad", ["25:00", "10", "ten", "", None, 10, "10:60", "9:00"])
def test_garbage_values_are_ignored(bad: object) -> None:
    base = tuple(avail("08:00", "18:00"))
    assert preferences.apply(base, {"no_tasks_before": bad, "no_tasks_after": bad}) == base


def test_midnight_limits_add_nothing() -> None:
    base = tuple(avail("08:00", "18:00"))
    assert preferences.apply(base, {"no_tasks_before": "00:00"}) == base


@settings(max_examples=60, deadline=None)
@given(
    case=st.sampled_from(CASES),
    before=st.integers(min_value=6 * 60, max_value=14 * 60).map(lambda m: m - m % 5),
    after=st.integers(min_value=15 * 60, max_value=20 * 60).map(lambda m: m - m % 5),
    estimates=st.lists(st.integers(min_value=15, max_value=90), min_size=1, max_size=8),
)
def test_the_planner_never_places_work_outside_the_stated_limits(
    case: tuple[str, datetime], before: int, after: int, estimates: list[int]
) -> None:
    tz, now = case
    t_before, t_after = f"{before // 60:02d}:{before % 60:02d}", f"{after // 60:02d}:{after % 60:02d}"
    windows = preferences.apply(
        tuple(avail("06:00", "20:00", tz=None)), {"no_tasks_before": t_before, "no_tasks_after": t_after}
    )
    tasks = [PlanTask(id=i + 1, title=f"t{i}", estimate_min=m) for i, m in enumerate(estimates)]
    out = place(tasks, [], windows, 600, 1.0, 5, now=now, tz=tz, quiet=None)
    assert out.adds, "something should fit in a wide window"
    for block in out.adds:
        start, end = utc_to_local(block.start_utc, tz), utc_to_local(block.end_utc, tz)
        assert start.hour * 60 + start.minute >= before, (block, t_before)
        assert end.date() == start.date() and end.hour * 60 + end.minute <= after, (block, t_after)
