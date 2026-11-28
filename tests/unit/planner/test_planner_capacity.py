from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from planner_helpers import NOW_EPOCH, NY, add_task

from momentum.db import repo
from momentum.planner import capacity as cap


def rows(ratios: list[float], base: int = 1000) -> list[dict[str, int | None]]:
    return [
        {"estimate_min": 100, "actual_min": round(100 * r), "completed_utc": base + i} for i, r in enumerate(ratios)
    ]


def test_capacity_defaults_and_override() -> None:
    day = date(2027, 2, 3)
    assert cap.daily_capacity(day, 300) == 300
    ov = [cap.CapacityOverride(date(2027, 2, 1), date(2027, 2, 7), 0.5)]
    assert cap.daily_capacity(day, 300, ov) == 150
    assert cap.daily_capacity(date(2027, 2, 7), 300, ov) == 150  # inclusive end
    assert cap.daily_capacity(date(2027, 2, 8), 300, ov) == 300


def test_overlapping_overrides_smallest_wins_and_clamp() -> None:
    day = date(2027, 2, 3)
    ov = [cap.CapacityOverride(day, day, 0.8), cap.CapacityOverride(day, day, 0.6)]
    assert cap.override_factor(day, ov) == 0.6
    assert cap.override_factor(day, [cap.CapacityOverride(day, day, 0.05)]) == 0.2
    assert cap.override_factor(day, [cap.CapacityOverride(day, day, 3.0)]) == 1.0


def test_capacity_uses_local_date_of_the_zone() -> None:
    instant = datetime(2027, 3, 1, 23, 30, tzinfo=UTC)
    assert cap.local_date_of(instant, "Pacific/Auckland") == date(2027, 3, 2)  # UTC+13
    assert cap.local_date_of(instant, NY) == date(2027, 3, 1)
    ov = [cap.CapacityOverride(date(2027, 3, 2), date(2027, 3, 2), 0.5)]
    assert cap.daily_capacity(cap.local_date_of(instant, "Pacific/Auckland"), 300, ov) == 150
    assert cap.daily_capacity(cap.local_date_of(instant, NY), 300, ov) == 300


def test_capacity_by_day() -> None:
    days = [date(2027, 2, 1), date(2027, 2, 2)]
    ov = [cap.CapacityOverride(days[1], days[1], 0.2)]
    assert cap.capacity_by_day(days, 300, ov) == {days[0]: 300, days[1]: 60.0}


def test_buffer_default_below_ten_samples() -> None:
    assert cap.buffer_factor(rows([2.0] * 9)) == 1.3
    assert cap.buffer_factor([], default=1.5) == 1.5


def test_buffer_median_and_clamps() -> None:
    assert cap.buffer_factor(rows([1.5] * 10)) == pytest.approx(1.5)
    assert cap.buffer_factor(rows([3.0] * 10)) == 2.0
    assert cap.buffer_factor(rows([0.5] * 10)) == 1.0
    assert cap.buffer_factor(rows([1.2, 1.2, 1.2, 1.2, 1.2, 1.6, 1.6, 1.6, 1.6, 1.6])) == pytest.approx(
        1.4
    )  # even median
    assert cap.buffer_factor(rows([1.1, 1.1, 1.1, 1.1, 1.1, 1.1, 1.1, 1.1, 1.1, 1.9, 1.9])) == pytest.approx(1.1)


def test_buffer_uses_only_the_last_30_with_actuals() -> None:
    old = rows([2.0] * 20, base=1000)
    recent = rows([1.2] * 30, base=5000)
    assert cap.buffer_factor(old + recent) == pytest.approx(1.2)
    no_actuals = [{"estimate_min": 60, "actual_min": None, "completed_utc": 9000 + i} for i in range(40)]
    assert cap.buffer_factor(no_actuals + rows([1.5] * 10)) == pytest.approx(1.5)
    mixed = [*rows([1.5] * 10), {"estimate_min": None, "actual_min": 5, "completed_utc": 1}]
    assert cap.buffer_factor(mixed) == pytest.approx(1.5)


def test_buffer_from_db_and_overrides_from_db(conn: sqlite3.Connection) -> None:
    for i in range(10):
        add_task(conn, f"t{i}", estimate_min=60, status="done", actual_min=90, completed_utc=NOW_EPOCH + i)
    add_task(conn, "open", estimate_min=60)
    assert cap.buffer_from_conn(conn) == pytest.approx(1.5)
    repo.insert_capacity_override(conn, start_date="2027-02-01", end_date="2027-02-07", cap_factor=0.5)
    ov = cap.load_overrides(conn)
    assert ov == [cap.CapacityOverride(date(2027, 2, 1), date(2027, 2, 7), 0.5)]


def test_demand_report_shows_numbers_and_never_drops() -> None:
    days = [date(2027, 2, 1) + timedelta(days=i) for i in range(7)]
    report = cap.demand_vs_capacity([600] * 5, days, 300, buffer=1.3)
    assert report.demand_min == 3900 and report.capacity_min == 2100
    assert report.shortfall_min == 1800
    assert "65 h needed, 35 h available over 7 days" in report.describe()
    assert cap.demand_vs_capacity([60], days, 300).shortfall_min == 0
