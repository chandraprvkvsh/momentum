"""Greedy first-fit placement over a short horizon (PLAN T4). Pure, deterministic, additions only.

How it works
- Free slots = availability windows of kind work/focus_high/focus_low (overlaps resolved in favour of
  focus_high, then focus_low, then work) minus quiet/unavailable windows, minus quiet hours, minus
  committed or pinned blocks, with a 10 minute transition kept around every fixed and every placed
  block, and nothing before `now`.
- All wall times are built as local wall time + IANA zone and converted with `timeutil.local_to_utc`,
  so a block that spans a DST change has the right UTC length and no block can sit in a nonexistent
  local time (placement works in UTC minutes from there on).
- Tasks are ordered by (dependency order, due date, priority, created, id). A task reserves
  ceil(estimate x buffer) minutes. High-energy tasks look in focus_high slots first, low-energy in
  focus_low first. A task that fits in one slot (<= 120 min) stays in one block; otherwise it is split
  into blocks of at most 120 min and at most 180 min per task per day (so a 6 h study task is spread
  over several days).
- Each local day: placed minutes (plus `committed_load`) must stay <= floor(cap x override factor).
- Fixed blocks never count as load and are never touched; the result only lists additions.
- A task that cannot finish before its due date (or inside the horizon), or whose prerequisite could
  not be placed or ends after the due date, goes to `unplaced` with a numeric reason.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from momentum.config import Settings
from momentum.interfaces import (
    AvailabilityWindow,
    Conflict,
    FixedBlock,
    PlannedBlock,
    PlanTask,
    ScheduleProposal,
    Unplaced,
)
from momentum.planner import conflicts as cf
from momentum.planner.capacity import CapacityOverride, daily_capacity
from momentum.timeutil.quiet import parse_hhmm
from momentum.timeutil.zones import local_to_utc, validate_zone

__all__ = [
    "MAX_CHUNK_MIN",
    "MAX_TASK_DAY_MIN",
    "MIN_CHUNK_MIN",
    "TRANSITION_MIN",
    "availability_from_rows",
    "fixed_blocks_from_rows",
    "free_minutes_by_day",
    "place",
    "window_days",
]

TRANSITION_MIN = 10
MAX_CHUNK_MIN = 120
MAX_TASK_DAY_MIN = 180
MIN_CHUNK_MIN = 15
ALIGN_S = 300
_POSITIVE = ("focus_high", "focus_low", "work")
_NEGATIVE = ("quiet", "unavailable")
_FAR = 1 << 60

Interval = tuple[int, int]
DEFAULT_QUIET = (Settings().quiet_start, Settings().quiet_end)


# --------------------------------------------------------------------------- row adapters


def fixed_blocks_from_rows(rows: Iterable[Any]) -> list[FixedBlock]:
    """Committed `time_blocks` rows (any kind) as FixedBlock objects. Other statuses are ignored."""
    return [
        FixedBlock(
            start_utc=datetime.fromtimestamp(row["start_utc"], UTC),
            end_utc=datetime.fromtimestamp(row["end_utc"], UTC),
            title=row["title"],
            pinned=bool(row["pinned"]),
        )
        for row in rows
        if row["status"] == "committed"
    ]


def availability_from_rows(rows: Iterable[Any]) -> list[AvailabilityWindow]:
    return [
        AvailabilityWindow(
            weekday=row["weekday"],
            start=parse_hhmm(row["start_local"]),
            end=parse_hhmm(row["end_local"]),
            kind=row["kind"],
            tz=row["tz"],
        )
        for row in rows
    ]


# --------------------------------------------------------------------------- interval helpers


def _merge(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(i for i in intervals if i[1] > i[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract(base: Interval, cuts: Sequence[Interval]) -> list[Interval]:
    """`base` minus merged, sorted `cuts`."""
    pieces: list[Interval] = []
    cursor, end = base
    for cut_start, cut_end in cuts:
        if cut_end <= cursor:
            continue
        if cut_start >= end:
            break
        if cut_start > cursor:
            pieces.append((cursor, cut_start))
        cursor = max(cursor, cut_end)
        if cursor >= end:
            break
    if cursor < end:
        pieces.append((cursor, end))
    return pieces


def _align_up(seconds: int) -> int:
    return -(-seconds // ALIGN_S) * ALIGN_S


def _wall(day: date, at: time, zone: str) -> int:
    return int(local_to_utc(datetime.combine(day, at), zone).utc.timestamp())


def _midnight(day: date, zone: str) -> int:
    return _wall(day, time(0, 0), zone)


# --------------------------------------------------------------------------- slots


@dataclass(slots=True)
class _Slot:
    start: int
    end: int
    kind: str
    day: date
    zone: str


def _build_slots(
    availability: Sequence[AvailabilityWindow],
    fixed_blocks: Sequence[FixedBlock],
    *,
    first_day: date,
    horizon_days: int,
    now_s: int,
    tz: str,
    quiet: tuple[str, str] | None,
    transition_s: int,
) -> list[_Slot]:
    cuts: list[Interval] = [(0, _align_up(now_s))]
    for block in fixed_blocks:
        cuts.append((int(block.start_utc.timestamp()) - transition_s, int(block.end_utc.timestamp()) + transition_s))
    if quiet is not None and quiet[0] != quiet[1]:
        q_start, q_end = parse_hhmm(quiet[0]), parse_hhmm(quiet[1])
        for offset in range(-1, horizon_days + 1):
            day = first_day + timedelta(days=offset)
            if q_start < q_end:
                cuts.append((_wall(day, q_start, tz), _wall(day, q_end, tz)))
            else:
                cuts.append((_wall(day, q_start, tz), _wall(day + timedelta(days=1), q_end, tz)))
    positives: dict[str, list[tuple[date, str, Interval]]] = {kind: [] for kind in _POSITIVE}
    for offset in range(-1, horizon_days):
        day = first_day + timedelta(days=offset)
        for window in availability:
            if window.weekday != day.weekday():
                continue
            zone = window.tz or tz
            start = _wall(day, window.start, zone)
            if window.kind in _NEGATIVE:
                if window.end > window.start:
                    end = _wall(day, window.end, zone)
                else:  # crosses midnight (for example quiet 22:00-06:00) or ends at 24:00
                    end = _wall(day + timedelta(days=1), window.end, zone)
                cuts.append((start, end))
            elif window.kind in positives and offset >= 0:
                if window.end > window.start:
                    end = _wall(day, window.end, zone)
                elif window.end == time(0, 0) and window.start != time(0, 0):
                    end = _midnight(day + timedelta(days=1), zone)
                else:
                    continue
                if end > start:
                    positives[window.kind].append((day, zone, (start, end)))
    merged_cuts = _merge(cuts)
    slots: list[_Slot] = []
    claimed: list[Interval] = []
    for kind in _POSITIVE:
        for day, zone, window_iv in sorted(positives[kind], key=lambda item: item[2]):
            for piece in _subtract(window_iv, claimed):
                for free in _subtract(piece, merged_cuts):
                    start = _align_up(free[0])
                    if free[1] - start >= 60:
                        slots.append(_Slot(start, free[1], kind, day, zone))
            # claim as we go, so duplicate or overlapping windows of one kind never double-book time
            claimed = _merge([*claimed, window_iv])
    slots.sort(key=lambda s: (s.start, s.end, s.kind))
    return slots


def free_minutes_by_day(
    availability: Sequence[AvailabilityWindow],
    fixed_blocks: Sequence[FixedBlock],
    *,
    now: datetime,
    tz: str,
    horizon_days: int,
    quiet: tuple[str, str] | None = DEFAULT_QUIET,
    transition_min: int = TRANSITION_MIN,
) -> dict[date, int]:
    """Free minutes per local day before any task is placed (windows minus events, blocks, quiet hours, the past)."""
    now_s = int(now.timestamp())
    first_day = datetime.fromtimestamp(now_s, UTC).astimezone(validate_zone(tz)).date()
    out = {first_day + timedelta(days=i): 0 for i in range(horizon_days)}
    for slot in _build_slots(
        availability,
        fixed_blocks,
        first_day=first_day,
        horizon_days=horizon_days,
        now_s=now_s,
        tz=tz,
        quiet=quiet,
        transition_s=transition_min * 60,
    ):
        if slot.day in out:
            out[slot.day] += (slot.end - slot.start) // 60
    return out


def window_days(availability: Sequence[AvailabilityWindow], first_day: date, horizon_days: int) -> set[date]:
    """The local days in the horizon that have at least one working window at all (whatever is in the way)."""
    return {
        first_day + timedelta(days=i)
        for i in range(horizon_days)
        for w in availability
        if w.kind in _POSITIVE and w.weekday == (first_day + timedelta(days=i)).weekday()
    }


# --------------------------------------------------------------------------- allocation


@dataclass(slots=True)
class _State:
    slots: list[_Slot]
    load: dict[date, int]
    task_day: dict[tuple[int, date], int]

    def copy(self) -> _State:
        slots = [_Slot(s.start, s.end, s.kind, s.day, s.zone) for s in self.slots]
        return _State(slots, dict(self.load), dict(self.task_day))


@dataclass(frozen=True, slots=True)
class _Chunk:
    start: int
    end: int
    zone: str
    day: date


def _passes(energy: str | None) -> tuple[tuple[str, ...] | None, ...]:
    if energy == "high":
        return (("focus_high",), None)
    if energy == "low":
        return (("focus_low",), None)
    return (None,)


def _allocate(
    state: _State,
    *,
    task_id: int,
    need: int,
    energy: str | None,
    ready: int,
    deadline: int,
    cap_of: Mapping[date, int],
    transition_s: int,
) -> list[_Chunk]:
    """Place up to `need` minutes into `state` (mutated). Returns the chunks placed (may fall short)."""
    chunks: list[_Chunk] = []
    remaining = need
    ready = _align_up(ready)

    def room(slot: _Slot) -> tuple[int, int]:
        start = max(slot.start, ready)
        start = _align_up(start)
        end = min(slot.end, deadline)
        minutes = (end - start) // 60
        cap_left = cap_of.get(slot.day, 0) - state.load.get(slot.day, 0)
        task_left = MAX_TASK_DAY_MIN - state.task_day.get((task_id, slot.day), 0)
        return start, min(minutes, cap_left, task_left)

    def take(slot: _Slot, start: int, minutes: int) -> None:
        end = start + minutes * 60
        cut_start, cut_end = start - transition_s, end + transition_s
        kept: list[_Slot] = []
        for other in state.slots:  # the transition applies to every slot it touches, not just this one
            if other.end <= cut_start or other.start >= cut_end:
                kept.append(other)
                continue
            if cut_start - other.start >= 60:
                kept.append(_Slot(other.start, cut_start, other.kind, other.day, other.zone))
            right = _align_up(cut_end)
            if other.end - right >= 60:
                kept.append(_Slot(right, other.end, other.kind, other.day, other.zone))
        kept.sort(key=lambda s: (s.start, s.end, s.kind))
        state.slots = kept
        state.load[slot.day] = state.load.get(slot.day, 0) + minutes
        key = (task_id, slot.day)
        state.task_day[key] = state.task_day.get(key, 0) + minutes
        chunks.append(_Chunk(start, end, slot.zone, slot.day))

    def candidates() -> Iterable[_Slot]:
        for kinds in _passes(energy):
            for slot in list(state.slots):
                if kinds is None or slot.kind in kinds:
                    yield slot

    if need <= MAX_CHUNK_MIN:
        for slot in candidates():
            start, fit = room(slot)
            if fit >= need:
                take(slot, start, need)
                return chunks
    while remaining > 0:
        picked: tuple[_Slot, int, int] | None = None
        for slot in candidates():
            start, fit = room(slot)
            size = min(fit, MAX_CHUNK_MIN, remaining)
            if size >= min(MIN_CHUNK_MIN, remaining):
                picked = (slot, start, size)
                break
        if picked is None:
            break
        take(*picked)
        remaining -= picked[2]
    return chunks


# --------------------------------------------------------------------------- ordering


def _order(tasks: Mapping[int, PlanTask]) -> tuple[list[int], list[int]]:
    """Dependency (topological) order with ties by (due, priority, created, id). Second list: leftovers (cycles)."""

    def key(t: PlanTask) -> tuple[int, int, int, int]:
        due = t.due_date.toordinal() if t.due_date is not None else _FAR
        return (due, t.priority, t.created_utc, t.id)

    deps = {tid: {d for d in t.depends_on if d in tasks and d != tid} for tid, t in tasks.items()}
    selfdep = {tid for tid, t in tasks.items() if tid in t.depends_on}
    waiting = {tid: set(d) for tid, d in deps.items()}
    dependents: dict[int, list[int]] = {tid: [] for tid in tasks}
    for tid, d in deps.items():
        for prereq in d:
            dependents[prereq].append(tid)
    heap = [(key(tasks[tid]), tid) for tid, w in waiting.items() if not w and tid not in selfdep]
    heapq.heapify(heap)
    order: list[int] = []
    while heap:
        _, tid = heapq.heappop(heap)
        order.append(tid)
        for child in dependents[tid]:
            waiting[child].discard(tid)
            if not waiting[child] and child not in selfdep:
                heapq.heappush(heap, (key(tasks[child]), child))
    done = set(order)
    return order, sorted(tid for tid in tasks if tid not in done)


def _fmt_day(seconds: int, tz: str) -> str:
    return datetime.fromtimestamp(seconds, UTC).astimezone(validate_zone(tz)).date().isoformat()


# --------------------------------------------------------------------------- place


def place(
    tasks: Sequence[PlanTask],
    fixed_blocks: Sequence[FixedBlock],
    availability: Sequence[AvailabilityWindow],
    cap: int,
    buffer: float,
    horizon_days: int = 7,
    *,
    now: datetime,
    tz: str,
    overrides: Sequence[CapacityOverride] = (),
    committed_load: Mapping[date, int] | None = None,
    quiet: tuple[str, str] | None = DEFAULT_QUIET,
    transition_min: int = TRANSITION_MIN,
    place_overdue: bool = False,
) -> ScheduleProposal:
    """Propose blocks for `tasks`. Never reads a clock, never mutates its inputs.

    `now` is an aware instant; `tz` the planning zone (days, quiet hours and due dates are local dates in
    it unless a window carries its own zone). `quiet` is (start, end) as HH:MM (default: the Settings
    defaults 21:30-08:00), or None for no quiet hours. `committed_load` is minutes already committed
    per local day that count against the cap (fixed blocks never do). With `place_overdue` a task whose due date has
    already passed is placed in the nearest free time instead of being refused (planning "today" or "the week");
    the default keeps feasibility checks (moving a task past its date) strict.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("place needs an aware `now`")
    now_s = int(now.timestamp())
    first_day = datetime.fromtimestamp(now_s, UTC).astimezone(validate_zone(tz)).date()
    transition_s = transition_min * 60
    horizon_end = _midnight(first_day + timedelta(days=horizon_days), tz)
    days = [first_day + timedelta(days=i) for i in range(horizon_days)]
    cap_of = {d: math.floor(daily_capacity(d, cap, overrides) + 1e-9) for d in days}
    base = _State(
        slots=_build_slots(
            availability,
            fixed_blocks,
            first_day=first_day,
            horizon_days=horizon_days,
            now_s=now_s,
            tz=tz,
            quiet=quiet,
            transition_s=transition_s,
        ),
        load={d: v for d, v in (committed_load or {}).items()},
        task_day={},
    )

    by_id: dict[int, PlanTask] = {}
    for task in tasks:
        by_id.setdefault(task.id, task)
    unique = list(by_id.values())
    found: list[Conflict] = [
        *cf.detect_dependency_cycles(unique),
        *cf.detect_dependency_inversions(unique),
    ]
    order, leftovers = _order(by_id)
    cyc_members = {i for c in found if c.kind == "dependency_cycle" for i in c.ids}

    unplaced: list[Unplaced] = []
    ends: dict[int, int] = {}
    chunks_by_task: dict[int, list[_Chunk]] = {}
    failed: set[int] = set()
    for tid in leftovers:
        failed.add(tid)
        reason = (
            "part of a dependency cycle, so no order exists"
            if tid in cyc_members
            else "waits for a task that is part of a dependency cycle"
        )
        unplaced.append(Unplaced(tid, reason))

    standalone: dict[int, int] = {}
    for tid in order:
        task = by_id[tid]
        deps = sorted(d for d in task.depends_on if d in by_id and d != tid)
        blocked_by = [d for d in deps if d in failed]
        if blocked_by:
            failed.add(tid)
            unplaced.append(Unplaced(tid, f"waits for '{by_id[blocked_by[0]].title}', which could not be placed"))
            continue
        if task.estimate_min <= 0:
            failed.add(tid)
            unplaced.append(Unplaced(tid, "has no usable estimate"))
            continue
        need = cf.needed_minutes(task.estimate_min, buffer)
        due_s = _midnight(task.due_date + timedelta(days=1), tz) if task.due_date is not None else None
        # A due date that has already passed cannot be met any more: the task goes into the nearest free time
        # (the list is ordered by due date, so these come first) instead of being refused for lack of time "before" it.
        overdue = place_overdue and due_s is not None and due_s <= now_s
        deadline = horizon_end if (due_s is None or overdue) else min(due_s, horizon_end)
        ready = max([now_s, *(ends[d] for d in deps)])
        dry = _allocate(
            base.copy(),
            task_id=tid,
            need=need,
            energy=task.energy,
            ready=now_s,
            deadline=deadline,
            cap_of=cap_of,
            transition_s=transition_s,
        )
        standalone[tid] = sum((c.end - c.start) // 60 for c in dry)
        trial = base.copy()
        got = _allocate(
            trial,
            task_id=tid,
            need=need,
            energy=task.energy,
            ready=ready,
            deadline=deadline,
            cap_of=cap_of,
            transition_s=transition_s,
        )
        placed = sum((c.end - c.start) // 60 for c in got)
        if placed >= need:
            base = trial
            chunks_by_task[tid] = got
            ends[tid] = max(c.end for c in got)
            continue
        failed.add(tid)
        if deps and due_s is not None and max(ends[d] for d in deps) >= deadline > now_s:
            late = max(deps, key=lambda d: ends[d])
            found.append(
                Conflict(
                    kind="dependency_due_before_prerequisite",
                    detail=(
                        f"'{task.title}' is due {task.due_date}, but its prerequisite '{by_id[late].title}' "
                        f"cannot end before {_fmt_day(ends[late], tz)}"
                    ),
                    ids=(tid, late),
                )
            )
            unplaced.append(
                Unplaced(
                    tid,
                    f"prerequisite '{by_id[late].title}' ends {_fmt_day(ends[late], tz)}, "
                    f"after the due date {task.due_date}",
                )
            )
            continue
        reason = _shortfall_reason(
            task, need, placed, None if overdue else due_s, deadline, now_s, horizon_days, buffer
        )
        if overdue:
            reason = f"the due date {task.due_date} has passed: {reason}"
        unplaced.append(Unplaced(tid, reason))

    found.extend(cf.detect_insufficient_time(unique, standalone, buffer))
    adds = sorted(
        (
            PlannedBlock(
                task_id=tid,
                start_utc=datetime.fromtimestamp(c.start, UTC),
                end_utc=datetime.fromtimestamp(c.end, UTC),
                tz=c.zone,
            )
            for tid, chunks in chunks_by_task.items()
            for c in chunks
        ),
        key=lambda b: (b.start_utc, b.task_id, b.end_utc),
    )
    return ScheduleProposal(adds=tuple(adds), unplaced=tuple(unplaced), conflicts=tuple(found))


def _shortfall_reason(
    task: PlanTask, need: int, free: int, due_s: int | None, deadline: int, now_s: int, horizon_days: int, buffer: float
) -> str:
    est = cf.fmt_minutes(task.estimate_min)
    prefix = f"needs {cf.fmt_minutes(need)} (estimate {est} x buffer {buffer:g})"
    if due_s is not None and due_s <= now_s:
        return f"the due date {task.due_date} has passed: {prefix}, no free time before the deadline"
    if due_s is not None and due_s <= deadline:
        return f"{prefix}, {cf.fmt_minutes(free)} free before the deadline ({task.due_date})"
    return f"{prefix}, {cf.fmt_minutes(free)} free in the next {horizon_days} days"
