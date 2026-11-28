"""Helpers for the proactive daemon tests: committed rows, an overloaded week, snapshots."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from dhelpers import T0, Env, epoch

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import capture, context, proactive
from momentum.timeutil.zones import utc_to_local

WATCHED = [
    "time_blocks", "reminders", "tasks", "goals", "projects", "capacity_overrides", "task_deps", "task_events",
    "recurrences", "availability", "context_sections",
]  # fmt: skip


def add_task(db: sqlite3.Connection, title: str, now: datetime = T0, **fields: Any) -> int:
    values: dict[str, Any] = {"title": title, "next_action": title, "estimate_min": 30}
    values.update(fields)
    with write_tx(db):
        return repo.insert_task(db, epoch(now), **values)


def add_block(
    db: sqlite3.Connection,
    task_id: int | None,
    start: datetime,
    end: datetime,
    *,
    title: str = "block",
    tz: str = "UTC",
    kind: str = "task",
    status: str = "committed",
) -> int:
    with write_tx(db):
        return repo.insert_time_block(
            db,
            epoch(start),
            task_id=task_id,
            title=title,
            start_local=utc_to_local(start, tz).strftime("%Y-%m-%dT%H:%M"),
            end_local=utc_to_local(end, tz).strftime("%Y-%m-%dT%H:%M"),
            tz=tz,
            start_utc=epoch(start),
            end_utc=epoch(end),
            kind=kind,
            pinned=0,
            status=status,
        )


def seed_overload(env: Env, days: int = 14, *, start: datetime | None = None, tz: str | None = None) -> list[int]:
    """`days` days of 400 planned minutes against the 300 minute cap: the overloaded_days bottleneck."""
    first = (start or T0).replace(hour=9, minute=0, second=0)
    ids: list[int] = []
    for n in range(days):
        tid = add_task(env.db, f"Big job {n}", priority=min(n + 1, 3), estimate_min=100)
        day = first + timedelta(days=n)
        add_block(env.db, tid, day, day + timedelta(minutes=400), title=f"Big job {n}", tz=tz or env.zone)
        ids.append(tid)
    return ids


def set_mode(env: Env, mode: str) -> None:
    proactive.set_mode(env.db, mode, now=env.clock.now_utc())


def daily_plan_on(env: Env) -> None:
    proactive.set_daily_plan_notify(env.db, True, now=env.clock.now_utc())


def adjustment_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return repo.list_rows(db, "proposals", where={"origin": "adjustment"})


def batch_ids(db: sqlite3.Connection) -> list[str]:
    seen: list[str] = []
    for row in adjustment_rows(db):
        if row["batch_id"] not in seen:
            seen.append(row["batch_id"])
    return seen


def snapshot(db: sqlite3.Connection, tables: list[str]) -> dict[str, list[tuple[Any, ...]]]:
    return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}  # noqa: S608


def soft_rows(db: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return repo.list_rows(db, "notifications", where={"soft": 1, **where})


def hold_capture(env: Env, when: datetime | None = None) -> int:
    """What the capture service stores for a crisis hold (placeholder text, status done, error safety_hold)."""
    return repo.insert_capture(
        env.db,
        epoch(when or env.clock.now_utc()),
        source="text",
        raw_text=capture.HELD_TEXT,
        is_paste=0,
        tz=env.zone,
        status="done",
        error="safety_hold",
    )


def prefill_soft(env: Env, n: int, *, local_date: str = "2027-01-12") -> None:
    for i in range(n):
        repo.insert_notification(
            env.db,
            epoch(T0),
            kind="reminder",
            soft=1,
            local_date=local_date,
            title=f"earlier {i}",
            body="b",
            channel="desktop",
            delivered_ok=1,
        )


def set_quiet(env: Env, start: str, end: str) -> None:
    context.set_quiet_hours(env.db, start, end, now=env.clock.now_utc())


NEW_YORK = "America/New_York"
UTC_ = UTC
