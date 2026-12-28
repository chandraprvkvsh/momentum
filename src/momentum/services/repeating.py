"""Repeating reminders the owner adds directly (the assistant's approved "remind me every Monday at 9").

The owner's own explicit action, like `tasks_ops.add_reminder_manually` for a one-off: no model, no proposal, audited
as actor `user`. `repeat` is a closed vocabulary, never RRULE text from outside:

    daily | weekdays | weekly:MO[,TU...] | monthly:<1-31> | monthly:-1 (the last day)

One recurrence row (the rule, with the first occurrence as its start) and one reminder row that points at it; the
reminder service (`momentum daemon`) expands and fires every occurrence.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm.injection import sanitise_label
from momentum.timeutil.recurrence import RecurSpec, RecurSpecError, spec_to_rrule

__all__ = ["add_repeating_reminder_manually", "rule_for"]

_WHEN_LOCAL = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})$")
_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_DAY_WORDS = dict(
    zip(_DAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"), strict=True)
)
MAX_REPEAT_CHARS = 40


def _ordinal(n: int) -> str:
    tail = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{tail}"


def rule_for(repeat: str) -> tuple[str, str]:
    """(RRULE text, plain words) for a `repeat` value. ValueError for anything outside the closed vocabulary."""
    raw = (repeat or "").strip()
    if not raw or len(raw) > MAX_REPEAT_CHARS:
        raise ValueError("A repeating reminder repeats daily, on weekdays, weekly on named days, or monthly on a day.")
    spec: RecurSpec | None = None
    words = ""
    if raw == "daily":
        spec, words = RecurSpec(freq="daily"), "every day"
    elif raw == "weekdays":
        spec, words = RecurSpec(freq="weekly", byweekday=_DAYS[:5]), "every weekday"
    elif raw.startswith("weekly:"):
        days = raw[len("weekly:") :].split(",")
        if days and all(d in _DAYS for d in days) and len(set(days)) == len(days):
            ordered = tuple(d for d in _DAYS if d in days)
            spec, words = (
                RecurSpec(freq="weekly", byweekday=ordered),
                "every " + " and ".join(_DAY_WORDS[d] for d in ordered),
            )
    elif raw.startswith("monthly:"):
        m = re.fullmatch(r"-1|[1-9]|[12]\d|3[01]", raw[len("monthly:") :])
        if m is not None:
            day = int(m.group(0))
            spec = RecurSpec(freq="monthly", bymonthday=day)
            words = "on the last day of every month" if day == -1 else f"on the {_ordinal(day)} of every month"
    if spec is None:
        raise ValueError("A repeating reminder repeats daily, on weekdays, weekly on named days, or monthly on a day.")
    try:
        return spec_to_rrule(spec), words
    except RecurSpecError as exc:  # cannot happen for the vocabulary above; never let it through as a 500
        raise ValueError(str(exc)) from None


def add_repeating_reminder_manually(
    db: sqlite3.Connection, title: str, when_local: str, repeat: str, *, now: datetime, tz: str
) -> tuple[int, bool]:
    """A repeating explicit reminder; `when_local` is the first occurrence (local wall time). Idempotent: an active
    reminder with the same title, rule and start is returned instead of a second row. Returns (reminder_id, created)."""
    clean = sanitise_label(title, max_len=200)
    if not clean:
        raise ValueError("A reminder needs a title.")
    m = _WHEN_LOCAL.match((when_local or "").strip())
    if m is None:
        raise ValueError("A reminder needs a date and time like 2027-01-31T09:30.")
    start_local = f"{m.group(1)}T{m.group(2)}"
    try:
        datetime.fromisoformat(start_local)
    except ValueError:
        raise ValueError("That is not a real date and time.") from None
    rrule, _words = rule_for(repeat)
    now_s = int(now.timestamp())
    with write_tx(db):
        row = db.execute(
            "SELECT r.id FROM reminders r JOIN recurrences rc ON rc.id=r.recurrence_id "
            "WHERE r.title=? AND r.active=1 AND rc.rrule=? AND rc.dtstart_local=? ORDER BY r.id LIMIT 1",
            (clean, rrule, start_local),
        ).fetchone()
        if row is not None:
            return int(row[0]), False
        rec_id = repo.insert_recurrence(
            db, now_s, rrule=rrule, dtstart_local=start_local, tz=None, time_mode="floating"
        )
        repo.write_audit(
            db, now_s, table_name="recurrences", row_id=rec_id, action="insert", actor="user",
            diff={"rrule": rrule, "manual": True},
        )  # fmt: skip
        rid = repo.insert_reminder(
            db, now_s, title=clean, fire_local=None, tz=tz, time_mode="floating", recurrence_id=rec_id,
            **{"class": "explicit"},
        )  # fmt: skip
        repo.write_audit(
            db, now_s, table_name="reminders", row_id=rid, action="insert", actor="user",
            diff={"title": clean, "repeat": repeat, "manual": True},
        )  # fmt: skip
    return rid, True
