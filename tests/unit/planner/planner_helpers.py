"""Shared helpers for planner tests: time builders, availability builders, invariant checks, DB setup."""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from momentum.db import repo
from momentum.interfaces import AvailabilityWindow, FixedBlock, PlanTask, ScheduleProposal
from momentum.planner.capacity import CapacityOverride, daily_capacity
from momentum.planner.conflicts import needed_minutes
from momentum.timeutil.zones import local_to_utc, utc_to_local

NY = "America/New_York"
NOW_EPOCH = 1_800_000_000


def local_utc(tz: str, year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """Aware UTC instant of a local wall time."""
    return local_to_utc(datetime(year, month, day, hour, minute), tz).utc


def avail(
    start: str = "08:00",
    end: str = "20:00",
    kind: str = "work",
    weekdays: Iterable[int] = range(7),
    tz: str | None = None,
) -> list[AvailabilityWindow]:
    h1, m1 = map(int, start.split(":"))
    h2, m2 = map(int, end.split(":"))
    return [AvailabilityWindow(d, time(h1, m1), time(h2, m2), kind, tz) for d in weekdays]  # type: ignore[arg-type]


def fixed(tz: str, y: int, m: int, d: int, start: str, end: str, title: str = "", pinned: bool = False) -> FixedBlock:
    h1, m1 = map(int, start.split(":"))
    h2, m2 = map(int, end.split(":"))
    return FixedBlock(local_utc(tz, y, m, d, h1, m1), local_utc(tz, y, m, d, h2, m2), title, pinned)


def task(tid: int, estimate: int = 60, **kw: Any) -> PlanTask:
    return PlanTask(id=tid, title=kw.pop("title", f"task {tid}"), estimate_min=estimate, **kw)


def minutes(block: Any) -> int:
    return int((block.end_utc - block.start_utc).total_seconds() // 60)


def check_invariants(
    proposal: ScheduleProposal,
    tasks: Sequence[PlanTask],
    fixed_blocks: Sequence[FixedBlock],
    *,
    cap: int,
    buffer: float,
    tz: str,
    now: datetime,
    overrides: Sequence[CapacityOverride] = (),
    quiet: tuple[str, str] | None = None,
    committed_load: dict[date, int] | None = None,
) -> None:
    """Assert the hard invariants: gaps, cap, dependency order, completeness, quiet hours."""
    adds = sorted(proposal.adds, key=lambda b: b.start_utc)
    gap = timedelta(minutes=10)
    for block in adds:
        assert block.end_utc > block.start_utc
        assert block.start_utc >= now
        for fx in fixed_blocks:
            assert block.end_utc + gap <= fx.start_utc or fx.end_utc + gap <= block.start_utc, (block, fx)
    for a, b in itertools.pairwise(adds):
        assert a.end_utc + gap <= b.start_utc, (a, b)
    load: dict[date, int] = dict(committed_load or {})
    for block in adds:
        day = utc_to_local(block.start_utc, tz).date()
        load[day] = load.get(day, 0) + minutes(block)
    for day, used in load.items():
        assert used <= daily_capacity(day, cap, overrides) + 1e-9, (day, used)
    by_task: dict[int, list[Any]] = {}
    for block in adds:
        by_task.setdefault(block.task_id, []).append(block)
    unplaced = {u.task_id for u in proposal.unplaced}
    ids = {t.id for t in tasks}
    assert set(by_task) | unplaced == ids
    assert not set(by_task) & unplaced
    for t in {t.id: t for t in tasks}.values():
        if t.id in by_task:
            assert sum(minutes(b) for b in by_task[t.id]) == needed_minutes(t.estimate_min, buffer)
            for dep in t.depends_on:
                if dep in ids and dep != t.id:
                    assert dep in by_task, "placed task whose prerequisite is not placed"
                    assert max(b.end_utc for b in by_task[dep]) <= min(b.start_utc for b in by_task[t.id])
    if quiet is not None and quiet[0] != quiet[1]:
        from momentum.timeutil.quiet import in_quiet_hours

        for block in adds:
            moment = block.start_utc
            while moment < block.end_utc:
                assert not in_quiet_hours(utc_to_local(moment, tz), quiet[0], quiet[1]), block
                moment += timedelta(minutes=5)
            assert not in_quiet_hours(utc_to_local(block.end_utc - timedelta(minutes=1), tz), quiet[0], quiet[1])


def add_task(conn: sqlite3.Connection, title: str = "t", **fields: Any) -> int:
    fields.setdefault("next_action", "do it")
    return repo.insert_task(conn, NOW_EPOCH, title=title, **fields)


def add_block(
    conn: sqlite3.Connection,
    task_id: int | None,
    start: datetime,
    end: datetime,
    *,
    tz: str = NY,
    kind: str = "task",
    status: str = "committed",
    pinned: int = 0,
    title: str = "block",
) -> int:
    return repo.insert_time_block(
        conn,
        NOW_EPOCH,
        task_id=task_id,
        title=title,
        start_local=utc_to_local(start, tz).strftime("%Y-%m-%dT%H:%M"),
        end_local=utc_to_local(end, tz).strftime("%Y-%m-%dT%H:%M"),
        tz=tz,
        start_utc=int(start.timestamp()),
        end_utc=int(end.timestamp()),
        kind=kind,
        status=status,
        pinned=pinned,
    )


def snapshot(conn: sqlite3.Connection, table: str = "time_blocks") -> list[tuple[Any, ...]]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]  # noqa: S608
