"""Nudge budget and quiet hours for soft nudges (PLAN section 4.3).

Soft nudges (block starts, daily plan, review prompts, digests of soft items) are capped per local
day and blocked in quiet hours. Explicit reminders ignore both; the quiet-hours warning for them
is shown when the reminder is confirmed, not here. Over-budget soft items stay pending and are
picked up at the next allowed time, where they arrive in one digest.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from momentum.config import Settings
from momentum.timeutil.quiet import in_quiet_hours_at
from momentum.timeutil.zones import utc_to_local

__all__ = ["in_quiet", "local_date", "soft_allowed", "soft_remaining", "soft_sent_today"]


def local_date(now_utc: datetime, tz: str) -> str:
    return utc_to_local(now_utc, tz).date().isoformat()


def in_quiet(now_utc: datetime, tz: str, settings: Settings) -> bool:
    return in_quiet_hours_at(now_utc, tz, settings.quiet_start, settings.quiet_end)


def soft_sent_today(db: sqlite3.Connection, now_utc: datetime, tz: str) -> int:
    """Soft notifications actually delivered to a channel on this local day."""
    row = db.execute(
        "SELECT count(*) FROM notifications WHERE local_date=? AND soft=1 AND delivered_ok=1",
        (local_date(now_utc, tz),),
    ).fetchone()
    return int(row[0])


def soft_remaining(db: sqlite3.Connection, now_utc: datetime, tz: str, settings: Settings) -> int:
    return max(settings.nudge_budget - soft_sent_today(db, now_utc, tz), 0)


def soft_allowed(db: sqlite3.Connection, now_utc: datetime, tz: str, settings: Settings) -> int:
    """How many soft notifications may be sent right now (0 in quiet hours or when over budget)."""
    if in_quiet(now_utc, tz, settings):
        return 0
    return soft_remaining(db, now_utc, tz, settings)
