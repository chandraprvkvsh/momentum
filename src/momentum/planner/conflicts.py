"""Conflict detection (PLAN section 4.2, deterministic list). Returns structured `Conflict` objects.

Kinds: `overlap`, `reminder_in_quiet_hours`, `dependency_due_before_prerequisite`, `dependency_cycle`,
`insufficient_time`. Detection never changes anything; it only reports.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from momentum.interfaces import Conflict, FixedBlock, PlanTask
from momentum.timeutil.quiet import in_quiet_hours_at

__all__ = [
    "ReminderSpec",
    "Span",
    "detect_block_overlaps",
    "detect_dependency_cycles",
    "detect_dependency_inversions",
    "detect_insufficient_time",
    "detect_quiet_reminders",
    "fmt_minutes",
    "needed_minutes",
]


def fmt_minutes(minutes: int) -> str:
    """Human text for a duration: '45 min', '6 h', '3.5 h'."""
    if minutes < 60:
        return f"{minutes} min"
    hours = f"{minutes / 60:.1f}".rstrip("0").rstrip(".")
    return f"{hours} h"


def needed_minutes(estimate_min: int, buffer: float) -> int:
    """Calendar minutes a task reserves: estimate times buffer, rounded up to a whole minute."""
    return math.ceil(estimate_min * buffer - 1e-9)


@dataclass(frozen=True, slots=True)
class Span:
    """A proposed time span (a block or an event) to test against committed blocks."""

    start_utc: datetime
    end_utc: datetime
    label: str = ""
    ref_id: int = 0


def detect_block_overlaps(proposed: Iterable[Span], fixed_blocks: Iterable[FixedBlock]) -> list[Conflict]:
    """One conflict per (proposed span, committed or pinned block) pair that overlaps in time.

    Touching ends do not overlap. `ids` holds the span's `ref_id`.
    """
    held = list(fixed_blocks)
    found: list[Conflict] = []
    for span in proposed:
        for block in held:
            if span.start_utc < block.end_utc and block.start_utc < span.end_utc:
                what = block.title or "a committed block"
                pin = " (pinned)" if block.pinned else ""
                found.append(
                    Conflict(
                        kind="overlap",
                        detail=f"'{span.label}' overlaps {what}{pin}",
                        ids=(span.ref_id,),
                    )
                )
    return found


@dataclass(frozen=True, slots=True)
class ReminderSpec:
    id: int
    fire_utc: datetime
    explicit: bool
    title: str = ""


def detect_quiet_reminders(
    reminders: Iterable[ReminderSpec], quiet_start: str, quiet_end: str, tz: str
) -> list[Conflict]:
    """Flag explicit reminders that fall in quiet hours (soft ones are held by the nudge budget instead)."""
    return [
        Conflict(
            kind="reminder_in_quiet_hours",
            detail=f"'{r.title}' is during your quiet hours; keep it?",
            ids=(r.id,),
        )
        for r in reminders
        if r.explicit and in_quiet_hours_at(r.fire_utc, tz, quiet_start, quiet_end)
    ]


def detect_dependency_inversions(tasks: Sequence[PlanTask]) -> list[Conflict]:
    """A dependent whose due date is before the due date of something it waits for."""
    by_id = {t.id: t for t in tasks}
    found: list[Conflict] = []
    for task in tasks:
        if task.due_date is None:
            continue
        for dep_id in task.depends_on:
            dep = by_id.get(dep_id)
            if dep is not None and dep.due_date is not None and task.due_date < dep.due_date:
                found.append(
                    Conflict(
                        kind="dependency_due_before_prerequisite",
                        detail=(
                            f"'{task.title}' is due {task.due_date.isoformat()}, before its prerequisite "
                            f"'{dep.title}' is due ({dep.due_date.isoformat()})"
                        ),
                        ids=(task.id, dep.id),
                    )
                )
    return found


def detect_dependency_cycles(tasks: Sequence[PlanTask]) -> list[Conflict]:
    """One conflict per dependency cycle (strongly connected group, or a task that waits for itself)."""
    ids = {t.id for t in tasks}
    graph = {t.id: sorted(d for d in set(t.depends_on) if d in ids) for t in tasks}
    index: dict[int, int] = {}
    low: dict[int, int] = {}
    on_stack: set[int] = set()
    stack: list[int] = []
    counter = 0
    groups: list[list[int]] = []
    for root in sorted(graph):
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            node, child = work.pop()
            if child == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            advanced = False
            for pos in range(child, len(graph[node])):
                nxt = graph[node][pos]
                if nxt not in index:
                    work.append((node, pos + 1))
                    work.append((nxt, 0))
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            if advanced:
                continue
            if low[node] == index[node]:
                group = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    group.append(member)
                    if member == node:
                        break
                groups.append(sorted(group))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    titles = {t.id: t.title for t in tasks}
    found = []
    for group in sorted(groups):
        if len(group) > 1 or group[0] in graph[group[0]]:
            names = ", ".join(f"'{titles[i]}'" for i in group)
            found.append(
                Conflict(kind="dependency_cycle", detail=f"these tasks wait for each other: {names}", ids=tuple(group))
            )
    return found


def detect_insufficient_time(
    tasks: Iterable[PlanTask], free_minutes: Mapping[int, int], buffer: float
) -> list[Conflict]:
    """A task whose estimate times buffer is larger than the free time before its due date.

    `free_minutes` maps task id to free minutes before the deadline (computed by placement).
    """
    found = []
    for task in tasks:
        free = free_minutes.get(task.id)
        need = needed_minutes(task.estimate_min, buffer)
        if free is not None and free < need:
            found.append(
                Conflict(
                    kind="insufficient_time",
                    detail=f"'{task.title}' needs {fmt_minutes(need)}, {fmt_minutes(free)} free before the deadline",
                    ids=(task.id,),
                )
            )
    return found
