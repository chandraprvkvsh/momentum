"""Daily capacity and the estimate buffer (PLAN T4).

All functions are pure. Rows come from an injected iterable, so tests need no database.
Capacity days are LOCAL dates in the zone the caller passes (the item's zone).
"""

from __future__ import annotations

import sqlite3
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from momentum.db import repo
from momentum.planner.conflicts import needed_minutes
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "BUFFER_MAX",
    "BUFFER_MIN",
    "BUFFER_SAMPLE_LIMIT",
    "BUFFER_WARMUP",
    "CapacityOverride",
    "DemandReport",
    "buffer_factor",
    "buffer_from_conn",
    "capacity_by_day",
    "daily_capacity",
    "demand_vs_capacity",
    "load_overrides",
    "local_date_of",
    "override_factor",
    "overrides_from_rows",
]

BUFFER_MIN = 1.0
BUFFER_MAX = 2.0
BUFFER_SAMPLE_LIMIT = 30
BUFFER_WARMUP = 10
"""Below this many samples the default buffer is used. The default itself is design judgement (UNVERIFIED)."""
FACTOR_MIN = 0.2
FACTOR_MAX = 1.0

RowLike = Mapping[str, Any] | sqlite3.Row


@dataclass(frozen=True, slots=True)
class CapacityOverride:
    """A date range (inclusive, local dates) in which capacity is scaled by `cap_factor`."""

    start_date: date
    end_date: date
    cap_factor: float


def overrides_from_rows(rows: Iterable[RowLike]) -> list[CapacityOverride]:
    """Convert `capacity_overrides` rows (ISO date strings) to CapacityOverride objects."""
    return [
        CapacityOverride(
            date.fromisoformat(row["start_date"]), date.fromisoformat(row["end_date"]), float(row["cap_factor"])
        )
        for row in rows
    ]


def load_overrides(conn: sqlite3.Connection) -> list[CapacityOverride]:
    return overrides_from_rows(repo.list_capacity_overrides(conn))


def local_date_of(utc: datetime, tz: str) -> date:
    """The local calendar date of an aware instant in `tz`."""
    return utc_to_local(utc, tz).date()


def override_factor(day: date, overrides: Iterable[CapacityOverride]) -> float:
    """Factor for a local date. Overlapping overrides: the smallest wins. Clamped to [0.2, 1.0]."""
    factors = [o.cap_factor for o in overrides if o.start_date <= day <= o.end_date]
    factor = min(factors) if factors else 1.0
    return min(max(factor, FACTOR_MIN), FACTOR_MAX)


def daily_capacity(day: date, cap: int, overrides: Iterable[CapacityOverride] = ()) -> float:
    """Planned minutes available on a local date: `cap` times the override factor."""
    return cap * override_factor(day, overrides)


def capacity_by_day(days: Iterable[date], cap: int, overrides: Iterable[CapacityOverride] = ()) -> dict[date, float]:
    held = list(overrides)
    return {day: daily_capacity(day, cap, held) for day in days}


def buffer_factor(rows: Iterable[RowLike], default: float = 1.3) -> float:
    """Median of actual_min / estimate_min over the last 30 completed tasks that have actuals.

    Rows need `actual_min`, `estimate_min`, `completed_utc`; rows without positive numbers for
    both minutes are ignored (done tasks with no actuals are not samples). Fewer than 10 samples
    returns `default` unchanged. The result is clamped to [1.0, 2.0].
    """
    usable = [
        row
        for row in rows
        if row["actual_min"] is not None
        and row["estimate_min"] is not None
        and row["actual_min"] > 0
        and row["estimate_min"] > 0
        and row["completed_utc"] is not None
    ]
    usable.sort(key=lambda row: row["completed_utc"], reverse=True)
    recent = usable[:BUFFER_SAMPLE_LIMIT]
    if len(recent) < BUFFER_WARMUP:
        return default
    median = statistics.median(row["actual_min"] / row["estimate_min"] for row in recent)
    return min(max(float(median), BUFFER_MIN), BUFFER_MAX)


def buffer_from_conn(conn: sqlite3.Connection, default: float = 1.3) -> float:
    """`buffer_factor` over the done tasks in the database."""
    return buffer_factor(repo.list_tasks(conn, status="done"), default)


@dataclass(frozen=True, slots=True)
class DemandReport:
    """Planned demand against capacity over a span of days. Code computes every number shown."""

    demand_min: int
    capacity_min: int
    shortfall_min: int
    """Demand beyond capacity (0 when it fits)."""
    days: int

    def describe(self) -> str:
        def hours(minutes: int) -> str:
            return f"{minutes / 60:.1f}".rstrip("0").rstrip(".") + " h"

        verdict = f"{hours(self.shortfall_min)} more than fits" if self.shortfall_min else "fits"
        return f"{hours(self.demand_min)} needed, {hours(self.capacity_min)} available over {self.days} days: {verdict}"


def demand_vs_capacity(
    estimates_min: Iterable[int],
    days: Iterable[date],
    cap: int,
    overrides: Iterable[CapacityOverride] = (),
    buffer: float = 1.3,
) -> DemandReport:
    """Sum of estimate x buffer against the summed daily capacity of `days`. Shows a conflict, never drops anything."""
    held = list(overrides)
    span = list(days)
    demand = sum(needed_minutes(e, buffer) for e in estimates_min)
    available = int(sum(daily_capacity(day, cap, held) for day in span))
    return DemandReport(demand, available, max(demand - available, 0), len(span))
