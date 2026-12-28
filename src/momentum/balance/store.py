"""Balance storage in momentum's own SQLite: targets and block preferences, quick-log entries, consent flags,
and the (non-secret) source locations. Every function takes an open connection; writes use `write_tx`.

Privacy: a relationship entry is a date, a duration and a short label the person chose. No names are required and
none are asked for. Nothing here is ever sent anywhere.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date

from momentum._core.timeutil.quiet import parse_hhmm

from momentum.balance.model import DEFAULT_TARGETS, LOG_KINDS, METRIC_BY_KEY, Target
from momentum.db import repo
from momentum.db.connection import write_tx

__all__ = [
    "CONSENT_SOURCES",
    "MAX_LABEL",
    "MAX_LOG_AGE_DAYS",
    "LogEntry",
    "SourceConfig",
    "StoreError",
    "add_log",
    "clean_keywords",
    "clean_label",
    "consent",
    "delete_log",
    "has_saved_targets",
    "is_first_run",
    "list_log",
    "load_source_config",
    "load_targets",
    "save_source_config",
    "save_targets",
    "set_consent",
    "set_sleep_min_hours",
    "sleep_min_minutes",
]

CONSENT_SOURCES = ("work", "vitalis")
MAX_LABEL = 40
MAX_LOG_AGE_DAYS = 60
MAX_KEYWORDS = 8
DEFAULT_SLEEP_HOURS = 7.0
_CTRL = re.compile(r"[\x00-\x1f\x7f<>]")


class StoreError(ValueError):
    """A value was refused. The message is plain words that may be shown to the owner."""


# --------------------------------------------------------------------------- targets


def _digits(days: Iterable[int]) -> str:
    return "".join(str(d) for d in sorted(set(days)))


def _keywords_text(words: Iterable[str]) -> str:
    return ", ".join(words)


def clean_keywords(raw: str | Iterable[str]) -> tuple[str, ...]:
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    words: list[str] = []
    for part in parts:
        word = " ".join(_CTRL.sub(" ", part).split()).lower()
        if not word:
            continue
        if not 2 <= len(word) <= 30:
            raise StoreError("Each keyword must be 2 to 30 characters.")
        if word not in words:
            words.append(word)
    if len(words) > MAX_KEYWORDS:
        raise StoreError(f"Use at most {MAX_KEYWORDS} keywords.")
    return tuple(words)


def check_target(t: Target) -> Target:
    """Validate and normalise one target row; raises StoreError in plain words."""
    if t.metric not in METRIC_BY_KEY:
        raise StoreError("Unknown target.")
    if not 0 <= t.target <= 99:
        raise StoreError("A weekly target is a whole number from 0 to 99 (0 means not tracked).")
    try:
        start, end = parse_hhmm(t.window_start), parse_hhmm(t.window_end)
    except ValueError:
        raise StoreError("Times are written as HH:MM, for example 18:30.") from None
    if not start < end:
        raise StoreError("The preferred window must end after it starts.")
    if not 15 <= t.block_min <= 240:
        raise StoreError("A protected block is 15 to 240 minutes.")
    window_min = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    if t.block_min > window_min:
        raise StoreError("The block is longer than the preferred window.")
    if any(not 0 <= d <= 6 for d in t.weekdays):
        raise StoreError("Weekdays are Monday to Sunday.")
    return replace(
        t,
        window_start=f"{start.hour:02d}:{start.minute:02d}",
        window_end=f"{end.hour:02d}:{end.minute:02d}",
        weekdays=tuple(sorted(set(t.weekdays))),
        keywords=clean_keywords(t.keywords),
    )


def load_targets(db: sqlite3.Connection) -> dict[str, Target]:
    """Saved targets over the defaults. A row that no longer validates is ignored in favour of the default."""
    out = dict(DEFAULT_TARGETS)
    for row in db.execute("SELECT * FROM balance_target"):
        if row["metric"] not in METRIC_BY_KEY:
            continue
        try:
            out[row["metric"]] = check_target(
                Target(
                    row["metric"],
                    int(row["target"]),
                    row["window_start"],
                    row["window_end"],
                    int(row["block_min"]),
                    tuple(int(c) for c in row["weekdays"]),
                    tuple(w for w in row["keywords"].split(", ") if w),
                )
            )
        except (StoreError, ValueError):
            continue
    return out


LATE_WORK_KEY = "balance_late_work"


def late_work_enabled(db: sqlite3.Connection) -> bool:
    """The owner's switch for the optional "work blocks ended after 22:00" fact line. Off until they turn it on."""
    return repo.get_setting(db, LATE_WORK_KEY, False) is True


def set_late_work(db: sqlite3.Connection, enabled: bool, *, now_s: int) -> None:
    with write_tx(db):
        repo.set_setting(db, LATE_WORK_KEY, bool(enabled), now_s)


def has_saved_targets(db: sqlite3.Connection) -> bool:
    """True once the owner has saved targets and at least one is above 0 (the defaults alone do not count)."""
    return db.execute("SELECT 1 FROM balance_target WHERE target>0 LIMIT 1").fetchone() is not None


def is_first_run(db: sqlite3.Connection) -> bool:
    """True while the owner has saved no targets and logged nothing (any week)."""
    return (
        db.execute("SELECT 1 FROM balance_target LIMIT 1").fetchone() is None
        and db.execute("SELECT 1 FROM balance_log LIMIT 1").fetchone() is None
    )


def save_targets(db: sqlite3.Connection, targets: Mapping[str, Target], *, now_s: int) -> None:
    """Validate every row first, then write all of them in one transaction (all or nothing)."""
    clean = [check_target(t) for t in targets.values()]
    with write_tx(db):
        for t in clean:
            db.execute(
                "INSERT INTO balance_target(metric, target, window_start, window_end, block_min, weekdays, keywords,"
                " updated_utc) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(metric) DO UPDATE SET target=excluded.target,"
                " window_start=excluded.window_start, window_end=excluded.window_end, block_min=excluded.block_min,"
                " weekdays=excluded.weekdays, keywords=excluded.keywords, updated_utc=excluded.updated_utc",
                (
                    t.metric,
                    t.target,
                    t.window_start,
                    t.window_end,
                    t.block_min,
                    _digits(t.weekdays),
                    _keywords_text(t.keywords),
                    now_s,
                ),
            )


def sleep_min_minutes(db: sqlite3.Connection) -> int:
    hours = repo.get_setting(db, "balance_sleep_min_hours", DEFAULT_SLEEP_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 3 <= hours <= 14:
        hours = DEFAULT_SLEEP_HOURS
    return round(float(hours) * 60)


def set_sleep_min_hours(db: sqlite3.Connection, hours: float, *, now_s: int) -> None:
    if not 3 <= hours <= 14:
        raise StoreError("Your sleep target is between 3 and 14 hours.")
    with write_tx(db):
        repo.set_setting(db, "balance_sleep_min_hours", round(hours, 2), now_s)


# --------------------------------------------------------------------------- quick log


def store_error_no_rowid() -> sqlite3.DatabaseError:
    return sqlite3.DatabaseError("insert returned no rowid")


@dataclass(frozen=True)
class LogEntry:
    id: int
    kind: str
    local_date: str
    minutes: int | None
    label: str | None


def clean_label(text: str | None) -> str | None:
    """A short label the person chose: single line, no angle brackets or control characters, at most 40 characters."""
    one = " ".join(_CTRL.sub(" ", text or "").split())[:MAX_LABEL].rstrip()
    return one or None


def add_log(
    db: sqlite3.Connection,
    *,
    kind: str,
    local_date: str,
    minutes: int | None,
    label: str | None,
    today: date,
    now_s: int,
) -> int:
    """Record one entry. A sleep entry replaces any earlier entry for the same night. Returns the new id."""
    if kind not in LOG_KINDS:
        raise StoreError("Choose what you are logging.")
    try:
        day = date.fromisoformat(local_date)
    except ValueError:
        raise StoreError("Enter the date as YYYY-MM-DD.") from None
    if day > today:
        raise StoreError("That date is in the future.")
    if (today - day).days > MAX_LOG_AGE_DAYS:
        raise StoreError(f"Entries can go back {MAX_LOG_AGE_DAYS} days.")
    if minutes is not None and not 1 <= minutes <= 1440:
        raise StoreError("A duration is 1 to 1440 minutes.")
    if kind == "sleep" and minutes is None:
        raise StoreError("Enter how long you slept.")
    clean = clean_label(label) if kind == "relationship" else None
    with write_tx(db):
        if kind == "sleep":
            db.execute("DELETE FROM balance_log WHERE kind='sleep' AND local_date=?", (day.isoformat(),))
        cur = db.execute(
            "INSERT INTO balance_log(kind, local_date, minutes, label, created_utc) VALUES (?,?,?,?,?)",
            (kind, day.isoformat(), minutes, clean, now_s),
        )
    if cur.lastrowid is None:
        raise store_error_no_rowid()
    return cur.lastrowid


def delete_log(db: sqlite3.Connection, entry_id: int) -> bool:
    with write_tx(db):
        return db.execute("DELETE FROM balance_log WHERE id=?", (entry_id,)).rowcount == 1


def list_log(db: sqlite3.Connection, start: date, end: date) -> list[LogEntry]:
    rows = db.execute(
        "SELECT id, kind, local_date, minutes, label FROM balance_log WHERE local_date>=? AND local_date<=? "
        "ORDER BY local_date DESC, id DESC",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return [LogEntry(r["id"], r["kind"], r["local_date"], r["minutes"], r["label"]) for r in rows]


# --------------------------------------------------------------------------- consent and source locations


def consent(db: sqlite3.Connection) -> dict[str, bool]:
    """Per-source consent. A source with no row is OFF."""
    saved = {r["source"]: bool(r["enabled"]) for r in db.execute("SELECT source, enabled FROM balance_consent")}
    return {s: saved.get(s, False) for s in CONSENT_SOURCES}


def set_consent(db: sqlite3.Connection, source: str, enabled: bool, *, now_s: int) -> None:
    if source not in CONSENT_SOURCES:
        raise StoreError("Unknown source.")
    with write_tx(db):
        db.execute(
            "INSERT INTO balance_consent(source, enabled, updated_utc) VALUES (?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET enabled=excluded.enabled, updated_utc=excluded.updated_utc",
            (source, int(enabled), now_s),
        )


@dataclass(frozen=True)
class SourceConfig:
    work_url: str = ""
    work_token_file: str = ""
    vitalis_path: str = ""


_KEYS = {
    "work_url": "balance_work_url",
    "work_token_file": "balance_work_token_file",
    "vitalis_path": "balance_vitalis_path",
}


def load_source_config(db: sqlite3.Connection) -> SourceConfig:
    def get(name: str) -> str:
        value = repo.get_setting(db, _KEYS[name], "")
        return value if isinstance(value, str) else ""

    return SourceConfig(get("work_url"), get("work_token_file"), get("vitalis_path"))


def save_source_config(db: sqlite3.Connection, config: SourceConfig, *, now_s: int) -> None:
    """Locations only (never a token value). The URL must be a loopback address; paths must be absolute."""
    from momentum.balance.adapters.work import loopback_base

    if config.work_url and loopback_base(config.work_url) is None:
        raise StoreError("The work summary address must be a local one, like http://127.0.0.1:8767.")
    for path in (config.work_token_file, config.vitalis_path):
        if path and (not path.startswith("/") or len(path) > 300 or _CTRL.search(path)):
            raise StoreError("Use a full path that starts with /.")
    with write_tx(db):
        for name, key in _KEYS.items():
            repo.set_setting(db, key, getattr(config, name).strip(), now_s)
