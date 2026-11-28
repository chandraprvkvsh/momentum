"""Shared helpers for the daemon tests (FakeClock, CaptureNotifier JSONL, tmp SQLite files)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from momentum.clock import FakeClock
from momentum.config import Settings
from momentum.daemon.notifiers import CaptureNotifier
from momentum.daemon.tick import TickResult, tick
from momentum.db import connection as dbc
from momentum.db import migrate, repo

T0 = datetime(2027, 1, 12, 12, 0, tzinfo=UTC)  # a Tuesday, midday in UTC
NOW_S = int(T0.timestamp())


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def open_db(path: Path) -> sqlite3.Connection:
    conn = dbc.connect(path / "app.db")
    migrate.migrate(conn, backups_dir=path / "bk", now=T0)
    return conn


@dataclass
class Env:
    db: sqlite3.Connection
    clock: FakeClock
    notifier: CaptureNotifier
    settings: Settings
    path: Path
    zone: str = "UTC"
    system_zone_value: str = "UTC"
    dnd: bool | None = False
    extra_notifiers: list[Any] = field(default_factory=list)

    def tick(self) -> TickResult:
        notifiers: list[Any] = [self.notifier, *self.extra_notifiers]
        return tick(
            self.db,
            self.clock,
            notifiers,
            self.settings,
            system_zone=lambda: self.system_zone_value,
            dnd_probe=lambda: self.dnd,
        )

    def lines(self) -> list[dict[str, Any]]:
        return self.notifier.read()

    def advance(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def tick_every(self, step: float, until: datetime) -> None:
        """Tick, then advance by `step`, until the clock reaches `until` (inclusive)."""
        while self.clock.now_utc() <= until:
            self.tick()
            self.clock.advance(step)

    def instance(self, instance_id: int) -> sqlite3.Row:
        row = repo.get_instance(self.db, instance_id)
        assert row is not None
        return row

    def notes(self, **where: Any) -> list[sqlite3.Row]:
        return repo.list_notifications(self.db, **where)


def make_env(tmp_path: Path, *, start: datetime = T0, zone: str = "UTC", **settings: Any) -> Env:
    db = open_db(tmp_path)
    repo.set_setting(db, "current_tz", zone, epoch(start))
    return Env(
        db=db,
        clock=FakeClock(start),
        notifier=CaptureNotifier(tmp_path / "capture.jsonl"),
        settings=Settings(**settings),
        path=tmp_path,
        zone=zone,
        system_zone_value=zone,
    )


def add_reminder(
    db: sqlite3.Connection,
    title: str = "Take meds",
    cls: str = "explicit",
    *,
    now_s: int = NOW_S,
    active: int = 1,
    **fields: Any,
) -> int:
    values: dict[str, Any] = {"title": title, "class": cls, "active": active}
    values.update(fields)
    if "recurrence_id" not in values:
        values.setdefault("fire_local", "2027-01-12T12:00")
        values.setdefault("tz", "UTC")
        values.setdefault("time_mode", "fixed_zone")
    return repo.insert_reminder(db, now_s, **values)


def add_instance(
    db: sqlite3.Connection,
    reminder_id: int,
    due: datetime,
    *,
    key: str | None = None,
    tz: str = "UTC",
    snooze_count: int = 0,
    status: str = "pending",
    claimed_utc: int | None = None,
) -> int:
    iid = repo.insert_instance_once(
        db,
        reminder_id=reminder_id,
        occurrence_key=key or due.strftime("%Y-%m-%dT%H:%M:%S"),
        due_local=due.strftime("%Y-%m-%dT%H:%M"),
        tz=tz,
        due_utc=epoch(due),
        snooze_count=snooze_count,
        status=status,
        claimed_utc=claimed_utc,
    )
    assert iid is not None
    return iid


def one_off(env: Env, due: datetime, title: str = "Take meds", cls: str = "explicit", **instance_fields: Any) -> int:
    rid = add_reminder(env.db, title, cls)
    return add_instance(env.db, rid, due, **instance_fields)


def add_recurrence(
    db: sqlite3.Connection, rrule: str, dtstart_local: str, tz: str | None, time_mode: str, *, now_s: int = NOW_S
) -> int:
    return repo.insert_recurrence(db, now_s, rrule=rrule, dtstart_local=dtstart_local, tz=tz, time_mode=time_mode)


def add_recurring_reminder(
    db: sqlite3.Connection,
    title: str,
    rrule: str,
    dtstart_local: str,
    tz: str | None,
    time_mode: str,
    *,
    cls: str = "explicit",
    created: datetime = T0,
) -> int:
    rec = add_recurrence(db, rrule, dtstart_local, tz, time_mode, now_s=epoch(created))
    return repo.insert_reminder(
        db,
        epoch(created),
        title=title,
        recurrence_id=rec,
        tz=tz,
        time_mode=time_mode,
        **{"class": cls},
    )


def instances_of(db: sqlite3.Connection, reminder_id: int) -> list[sqlite3.Row]:
    return repo.list_rows(db, "reminder_instances", where={"reminder_id": reminder_id}, order_by="due_utc")


def walk_fires(env: Env, reminder_id: int, count: int) -> list[sqlite3.Row]:
    """Tick to materialise, jump to the next due time, tick to fire; repeat `count` times."""
    for _ in range(count):
        env.tick()
        pending = [r for r in instances_of(env.db, reminder_id) if r["status"] == "pending"]
        assert len(pending) == 1, "exactly one pending (materialised) instance expected"
        target = datetime.fromtimestamp(pending[0]["due_utc"], UTC)
        if target > env.clock.now_utc():
            env.clock.set(target)
        env.tick()
        env.advance(30)
    return [r for r in instances_of(env.db, reminder_id) if r["status"] == "delivered"]


def jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


Predicate = Callable[[sqlite3.Row], bool]


class Crash(BaseException):
    """Raised by CrashAfterSend to model a crash between send and mark."""


class CrashAfterSend:
    """Delivers through `inner`, then 'crashes' before the daemon can record the delivery."""

    channel = "capture"

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def send(self, notification: Any) -> Any:
        self.inner.send(notification)
        raise Crash
