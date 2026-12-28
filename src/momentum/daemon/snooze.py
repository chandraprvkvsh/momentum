"""Snooze options, the three-snooze policy and notification action handling.

Options: 10 minutes, 1 hour, this evening (19:00 local, or +1 h once it is past 19:00) and tomorrow
morning (09:00 local). After MAX_SNOOZES snoozes an instance stops producing desktop notifications
and becomes an inbox card ("Reschedule, make it smaller, or let it go?"). Escalation means moving it
to review, never making it louder. Every state change is a conditional UPDATE through `db.repo`.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, time, timedelta

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "ACTION_DONE",
    "ACTION_SNOOZE_1H",
    "ACTION_SNOOZE_10M",
    "MAX_SNOOZES",
    "SNOOZE_OPTIONS",
    "apply_snooze",
    "handle_action",
    "needs_inbox_escalation",
    "snooze_target",
]

SNOOZE_OPTIONS = ("10m", "1h", "evening", "tomorrow")
MAX_SNOOZES = 3
EVENING = time(19, 0)
MORNING = time(9, 0)
ACTION_DONE = "done"
ACTION_SNOOZE_1H = "snooze_1h"
ACTION_SNOOZE_10M = "snooze_10m"  # wave 14: matches the console and voice default
_LOCAL_FORMAT = "%Y-%m-%dT%H:%M"


def needs_inbox_escalation(snooze_count: int) -> bool:
    return snooze_count >= MAX_SNOOZES


def _at(day: date, wall: time, tz: str) -> datetime:
    return local_to_utc(datetime.combine(day, wall), tz).utc.astimezone(UTC)


def snooze_target(option: str, now_utc: datetime, user_tz: str) -> tuple[datetime, str]:
    """(new due instant, its local wall time in `user_tz`) for a snooze option."""
    local = utc_to_local(now_utc, user_tz)
    if option == "10m":
        due = now_utc + timedelta(minutes=10)
    elif option == "1h":
        due = now_utc + timedelta(hours=1)
    elif option == "evening":
        due = _at(local.date(), EVENING, user_tz) if local.time() < EVENING else now_utc + timedelta(hours=1)
    elif option == "tomorrow":
        due = _at(local.date() + timedelta(days=1), MORNING, user_tz)
    else:
        raise ValueError(f"unknown snooze option: {option!r} (expected one of {SNOOZE_OPTIONS})")
    return due.astimezone(UTC), utc_to_local(due, user_tz).strftime(_LOCAL_FORMAT)


def apply_snooze(db: sqlite3.Connection, instance_id: int, option: str, now_s: int, user_tz: str) -> bool:
    """Snooze an open instance. False when it was already acknowledged, missed or cancelled."""
    row = repo.get_instance(db, instance_id)
    if row is None:
        return False
    now = datetime.fromtimestamp(now_s, UTC)
    due, _ = snooze_target(option, now, user_tz)
    due_local = utc_to_local(due, row["tz"]).strftime(_LOCAL_FORMAT)  # keep due_local paired with the instance tz
    with write_tx(db):
        changed = repo.snooze_instance(db, instance_id, due_utc=int(due.timestamp()), due_local=due_local)
        if changed:
            task_id = db.execute("SELECT task_id FROM reminders WHERE id=?", (row["reminder_id"],)).fetchone()
            if task_id is not None and task_id[0] is not None:
                repo.add_task_event(db, int(task_id[0]), "snoozed", "user", now_s, {"option": option})
    return changed


def handle_action(db: sqlite3.Connection, instance_id: int, action: str, now_s: int, user_tz: str) -> bool:
    """Apply a notification button: 'done' acknowledges, 'snooze_10m' / 'snooze_1h' snooze for 10 minutes / an hour."""
    if action == ACTION_DONE:
        with write_tx(db):
            return repo.acknowledge_instance(db, instance_id, now_s)
    if action == ACTION_SNOOZE_10M:
        return apply_snooze(db, instance_id, "10m", now_s, user_tz)
    if action == ACTION_SNOOZE_1H:
        return apply_snooze(db, instance_id, "1h", now_s, user_tz)
    return False
