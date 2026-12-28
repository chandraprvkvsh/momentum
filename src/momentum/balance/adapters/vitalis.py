"""vitalis reader: counts of exercise days and sleep nights, through a strict read-only SQLite open.

Tables read (allowlisted): activity_log (dates only), sleep_log (night and bed/wake clock times only). Free text
(`activity_as_stated`, notes, awakenings), conditions, medications, symptoms, labs and mood are not in the
allowlist and are never selected. Only dates are returned: a duration is worked out here, compared with the owner's
sleep target and thrown away. OFF by default: the caller reads it only when the owner switched it on.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path

from momentum._core.timeutil.zones import is_valid_zone, utc_to_local

from momentum.balance.adapters.ro import SourceDb, Unavailable, open_ro, short
from momentum.balance.week import Week

__all__ = ["EXPECTED_VERSION", "VitalisFacts", "read_vitalis"]

EXPECTED_VERSION = 3
ALLOWED = {
    "activity_log": frozenset({"id", "start_local", "created_utc", "deleted_utc", "tz"}),
    "sleep_log": frozenset({"id", "night_of", "bed_local", "wake_local", "deleted_utc"}),
}
MAX_ROWS = 5000
MIN_SLEEP_MIN, MAX_SLEEP_MIN = 30, 20 * 60


@dataclass(frozen=True)
class VitalisFacts:
    exercise_days: tuple[str, ...] | None = None
    exercise_reason: str | None = None
    sleep_met_days: tuple[str, ...] | None = None
    sleep_logged_days: tuple[str, ...] = ()
    sleep_reason: str | None = None


def _exercise(db: SourceDb, week: Week) -> tuple[str, ...]:
    db.require("activity_log", {"start_local", "created_utc", "deleted_utc", "tz"})
    rows = db.rows(
        "SELECT start_local, created_utc, tz FROM activity_log WHERE deleted_utc IS NULL "
        "AND ((start_local IS NOT NULL AND substr(start_local,1,10)>=? AND substr(start_local,1,10)<=?) "
        "OR (start_local IS NULL AND created_utc>=? AND created_utc<?)) LIMIT ?",
        (week.start.isoformat(), week.end.isoformat(), int(week.start_utc.timestamp()), int(week.end_utc.timestamp()),
         MAX_ROWS),
    )  # fmt: skip
    days: set[str] = set()
    for r in rows:
        if r["start_local"]:
            day = str(r["start_local"])[:10]
        else:
            zone = str(r["tz"]) if r["tz"] and is_valid_zone(str(r["tz"])) else week.tz
            day = utc_to_local(datetime.fromtimestamp(int(r["created_utc"]), UTC), zone).date().isoformat()
        if len(day) == 10 and week.start.isoformat() <= day <= week.end.isoformat():
            days.add(day)
    return tuple(sorted(days))


def _duration_min(bed: object, wake: object) -> int | None:
    """Minutes between two clock readings (ISO date-times, or HH:MM where the wake time is the next morning).

    None when either value is unreadable or the span is implausible (under 30 minutes or over 20 hours).
    """
    if not isinstance(bed, str) or not isinstance(wake, str):
        return None
    try:
        if len(bed.strip()) <= 5 and len(wake.strip()) <= 5:
            b_t, w_t = time.fromisoformat(bed.strip()), time.fromisoformat(wake.strip())
            minutes = (w_t.hour * 60 + w_t.minute) - (b_t.hour * 60 + b_t.minute)
            if minutes <= 0:
                minutes += 24 * 60
        else:
            minutes = int(
                (datetime.fromisoformat(wake.strip()) - datetime.fromisoformat(bed.strip())).total_seconds() // 60
            )
    except (ValueError, TypeError):
        return None
    return minutes if MIN_SLEEP_MIN <= minutes <= MAX_SLEEP_MIN else None


def _sleep(db: SourceDb, week: Week, min_minutes: int) -> tuple[tuple[str, ...], tuple[str, ...]]:
    db.require("sleep_log", {"night_of", "bed_local", "wake_local", "deleted_utc"})
    rows = db.rows(
        "SELECT night_of, bed_local, wake_local FROM sleep_log WHERE deleted_utc IS NULL "
        "AND night_of>=? AND night_of<=? LIMIT ?",
        (week.start.isoformat(), week.end.isoformat(), 200),
    )
    logged: set[str] = set()
    met: set[str] = set()
    for r in rows:
        minutes = _duration_min(r["bed_local"], r["wake_local"])
        if minutes is None:
            continue  # a night with no readable duration is neither "met" nor "short": it is simply not counted
        day = str(r["night_of"])[:10]
        logged.add(day)
        if minutes >= min_minutes:
            met.add(day)
    return tuple(sorted(met)), tuple(sorted(logged))


def read_vitalis(
    path: str | Path | None, week: Week, sleep_min_minutes: int, *, home: Path | None = None
) -> VitalisFacts:
    """Never raises. Each half (exercise, sleep) degrades on its own to an unavailable reason."""
    try:
        conn = open_ro(path, home)
    except Unavailable as exc:
        return VitalisFacts(exercise_reason=str(exc), sleep_reason=str(exc))
    except Exception as exc:  # last resort: a source must never take the page down
        reason = f"unreadable: {type(exc).__name__}"
        return VitalisFacts(exercise_reason=reason, sleep_reason=reason)
    db = SourceDb(conn, ALLOWED)
    try:
        facts = VitalisFacts()
        try:
            facts = VitalisFacts(exercise_days=_exercise(db, week))
        except Unavailable as exc:
            facts = VitalisFacts(exercise_reason=str(exc))
        except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            facts = VitalisFacts(exercise_reason=f"unreadable: {short(exc)[:60] or type(exc).__name__}")
        try:
            met, logged = _sleep(db, week, sleep_min_minutes)
            return VitalisFacts(facts.exercise_days, facts.exercise_reason, met, logged, None)
        except Unavailable as exc:
            return VitalisFacts(facts.exercise_days, facts.exercise_reason, None, (), str(exc))
        except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            reason = f"unreadable: {type(exc).__name__}"
            return VitalisFacts(facts.exercise_days, facts.exercise_reason, None, (), reason)
    finally:
        db.close()
