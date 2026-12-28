"""Plain data for the balance engine: areas, metrics, the owner's targets and what the sources reported.

Nothing here reads a database, the clock or the network.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "AREAS",
    "AREA_LABEL",
    "DEFAULT_TARGETS",
    "LOG_KINDS",
    "METRICS",
    "METRIC_BY_KEY",
    "SUGGESTABLE",
    "MetricDef",
    "Observation",
    "Target",
]

AREAS = ("startup", "body", "relationship", "rest")
AREA_LABEL = {"startup": "Startup", "body": "Body", "relationship": "Relationship", "rest": "Rest and other"}


@dataclass(frozen=True)
class MetricDef:
    key: str
    area: str
    label: str
    """Sentence-case label used in the facts table; lower-cased inside running text."""
    counts_days: bool
    """True: the count is the number of distinct local dates (two entries on one day count once)."""


METRICS: tuple[MetricDef, ...] = (
    MetricDef("deep_work", "startup", "Deep work blocks", False),
    MetricDef("outreach", "startup", "Outreach sent", False),
    MetricDef("exercise", "body", "Exercise sessions", True),
    MetricDef("sleep", "body", "Sleep nights at your target", True),
    MetricDef("quality_time", "relationship", "Relationship time", True),
    MetricDef("rest", "rest", "Rest blocks", False),
)
METRIC_BY_KEY = {m.key: m for m in METRICS}
LOG_KINDS = ("relationship", "exercise", "sleep", "deep_work", "rest")
"""Quick-log kinds. `relationship` feeds the `quality_time` metric."""
SUGGESTABLE = ("quality_time", "exercise", "deep_work", "rest")
"""Metrics that get protected-block suggestions, in the order they are offered (what quietly loses first)."""


@dataclass(frozen=True)
class Target:
    """One metric's weekly target and the owner's preferences for protecting time for it. `target` 0 = not tracked."""

    metric: str
    target: int
    window_start: str = "09:00"
    window_end: str = "17:00"
    block_min: int = 60
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    """Monday is 0. Only these weekdays get suggestions."""
    keywords: tuple[str, ...] = ()
    """Words in a committed time-block title that count the block toward this metric."""


DEFAULT_TARGETS: dict[str, Target] = {
    "deep_work": Target("deep_work", 4, "09:00", "12:00", 90, (0, 1, 2, 3, 4), ("deep work", "focus block")),
    "outreach": Target("outreach", 10),
    "exercise": Target(
        "exercise",
        3,
        "17:30",
        "20:00",
        60,
        (0, 1, 2, 3, 4, 5, 6),
        ("gym", "workout", "exercise", "run", "swim", "yoga", "training"),
    ),
    "sleep": Target("sleep", 5),
    "quality_time": Target(
        "quality_time", 2, "18:30", "21:30", 90, (0, 1, 2, 3, 4, 5, 6), ("time together", "date night", "quality time")
    ),
    "rest": Target("rest", 2, "14:00", "17:00", 60, (5, 6), ("rest", "nap")),
}


@dataclass(frozen=True)
class Observation:
    """What one source reports for one metric this week.

    `days` (distinct local dates) and `count` may both be given; the total is len(union of days) + sum of counts.
    Neither given = the source could not answer: `reason` then says why. `logged_days` are the dates a source has
    any data for (used so that "no data" is never read as "a short night").
    """

    metric: str
    source: str
    count: int | None = None
    days: tuple[str, ...] | None = None
    logged_days: tuple[str, ...] = ()
    planned: int = 0
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.count is not None or self.days is not None
