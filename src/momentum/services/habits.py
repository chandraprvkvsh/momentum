"""Habits (ADDENDUM-3 D7, phase P13): recurring reminders, shown as plain week counts.

A habit is an active reminder with a recurrence (its task is optional). The counts are `done of planned this week`
and the same for last week: no streaks, no scores, no percentages, no colours for "bad". Code computes every number.

One gentle rule: when the last `SLIP_RUN` (2) full days of a habit were not marked done, the person may be OFFERED a
smaller version. The offer is a `shrink` PROPOSAL (origin `review`, never applied here) and it goes through the
restraint rules: only when asked for in the app (nothing is sent, no daemon), at most one open at a time, one per
local day, a habit is left alone for 72 hours after an offer (even a rejected one), and none for 72 hours after a
note was held for safety. An offer does not use up the one daily adjustment bundle of `proactive` (a different origin).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm.injection import sanitise_label
from momentum.services import proactive, proposals
from momentum.timeutil import recurrence
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "COOLDOWN_S",
    "SLIP_RUN",
    "TEMPLATES",
    "Habit",
    "OfferResult",
    "Week",
    "count_line",
    "list_habits",
    "offer_shrink",
    "offer_status",
]

SLIP_RUN = 2
COOLDOWN_S = proactive.COOLDOWN_S
ORIGIN = "review"
TEMPLATES = {
    "why": "The last two days were not marked done. A smaller version may be easier to keep.",
    "mvv": "Do the two-minute version of: {title}",
    "this": "{done} of {planned} this week",
    "last": "{done} of {planned} last week",
}
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_MAX_WEEK_ITER = 400


@dataclass(frozen=True, slots=True)
class Week:
    done: int
    planned: int


@dataclass(frozen=True, slots=True)
class Habit:
    reminder_id: int
    task_id: int | None
    title: str
    cadence: str
    this_week: Week
    last_week: Week
    not_done_run: int
    """How many of the most recent full days in a row were not marked done."""
    offer: str
    """`available`, or why not (see `offer_status`)."""


@dataclass(frozen=True, slots=True)
class OfferResult:
    status: str
    """`created`, or why not: `not_habit`, `no_task`, `not_needed`, `hold`, `open`, `cooldown`, `daily_limit`."""
    proposal_id: int | None = None


def count_line(week: Week, *, last: bool = False) -> str:
    return TEMPLATES["last" if last else "this"].format(done=week.done, planned=week.planned)


# --------------------------------------------------------------------------- facts


def cadence(rec: sqlite3.Row | Mapping[str, Any]) -> str:
    """A repeat rule in words, e.g. "Every day at 08:00"."""
    parts: dict[str, str] = {}
    for chunk in str(rec["rrule"]).split(";"):
        key, _, val = chunk.partition("=")
        parts[key.upper()] = val
    at = str(rec["dtstart_local"])[11:16] or "09:00"
    freq, interval = parts.get("FREQ", ""), int(parts["INTERVAL"]) if parts.get("INTERVAL", "").isdigit() else 1
    if freq == "DAILY" and interval == 1:
        return f"Every day at {at}"
    if freq == "WEEKLY":
        codes = [c for c in parts.get("BYDAY", "").split(",") if c in _CODES]
        if len(set(codes)) == 7 and interval == 1:
            return f"Every day at {at}"
        if codes:
            names = ", ".join(_DAYS[_CODES.index(c)] for c in sorted(set(codes), key=_CODES.index))
            return f"{names} at {at}" if interval == 1 else f"{names} every {interval} weeks at {at}"
        day = _DAYS[datetime.fromisoformat(str(rec["dtstart_local"])).weekday()]
        return f"Every {'week' if interval == 1 else f'{interval} weeks'} on {day} at {at}"
    if freq == "MONTHLY":
        return (
            f"Monthly on day {parts.get('BYMONTHDAY', datetime.fromisoformat(str(rec['dtstart_local'])).day)} at {at}"
        )
    return "Repeats on a schedule"


def _week_bounds(today: Any) -> tuple[Any, Any]:
    monday = today - timedelta(days=today.weekday())
    return monday, monday + timedelta(days=6)


def _planned(rec: sqlite3.Row, monday: Any, sunday: Any, tz: str) -> int:
    zone = recurrence.effective_tz(rec["time_mode"], rec["tz"], tz)
    try:
        after = local_to_utc(datetime.combine(monday, datetime.min.time()), zone).utc - timedelta(seconds=1)
        count = 0
        for n, occ in enumerate(recurrence.occurrences(rec["rrule"], rec["dtstart_local"], zone, after_utc=after)):
            if occ.nominal_local.date() > sunday or n > _MAX_WEEK_ITER:
                break
            if occ.nominal_local.date() >= monday:
                count += 1
        return count
    except (recurrence.RecurSpecError, ValueError):
        return 0


def _done(db: sqlite3.Connection, reminder_id: int, first: Any, last: Any) -> int:
    row = db.execute(
        "SELECT count(*) FROM reminder_instances WHERE reminder_id=? AND status='acknowledged'"
        " AND substr(due_local,1,10) BETWEEN ? AND ?",
        (reminder_id, first.isoformat(), last.isoformat()),
    ).fetchone()
    return int(row[0])


def _not_done_run(db: sqlite3.Connection, reminder_id: int, today: Any) -> int:
    rows = db.execute(
        "SELECT status FROM reminder_instances WHERE reminder_id=? AND status<>'cancelled' AND substr(due_local,1,10)<?"
        " ORDER BY due_local DESC",
        (reminder_id, today.isoformat()),
    ).fetchall()
    run = 0
    for row in rows:
        if row["status"] == "acknowledged":
            break
        run += 1
    return run


def _habit_reminders(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return [r for r in repo.list_reminders(db) if r["recurrence_id"] is not None and r["active"]]


def list_habits(db: sqlite3.Connection, *, now: datetime, tz: str) -> list[Habit]:
    """Every habit with its week counts. Reads only; writes nothing."""
    today = utc_to_local(now, tz).date()
    monday, sunday = _week_bounds(today)
    prev_monday, prev_sunday = monday - timedelta(days=7), monday - timedelta(days=1)
    out: list[Habit] = []
    for rem in _habit_reminders(db):
        rec = repo.get_recurrence(db, rem["recurrence_id"])
        if rec is None:
            continue
        task_id = rem["task_id"]
        out.append(
            Habit(
                reminder_id=rem["id"],
                task_id=task_id,
                title=sanitise_label(rem["title"], max_len=200),
                cadence=cadence(rec),
                this_week=Week(_done(db, rem["id"], monday, sunday), _planned(rec, monday, sunday, tz)),
                last_week=Week(
                    _done(db, rem["id"], prev_monday, prev_sunday), _planned(rec, prev_monday, prev_sunday, tz)
                ),
                not_done_run=_not_done_run(db, rem["id"], today),
                offer="no_task" if task_id is None else offer_status(db, task_id, now=now, tz=tz),
            )
        )
    return out


# --------------------------------------------------------------------------- the offer


def _habit_proposals(db: sqlite3.Connection) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    import json

    found = []
    for row in repo.list_rows(db, "proposals", where={"origin": ORIGIN, "kind": "shrink"}):
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("habit") is True:
            found.append((row, payload))
    return found


def offer_status(db: sqlite3.Connection, task_id: int, *, now: datetime, tz: str) -> str:
    """What `offer_shrink` would do right now, as a read: `available` or the reason it would not."""
    task = repo.get_task(db, task_id)
    reminders = [r for r in _habit_reminders(db) if r["task_id"] == task_id]
    if task is None or task["status"] != "active" or not reminders:
        return "not_habit"
    today = utc_to_local(now, tz).date()
    if _not_done_run(db, reminders[0]["id"], today) < SLIP_RUN:
        return "not_needed"
    if proactive.crisis_hold_active(db, now=now):
        return "hold"
    now_s = int(now.timestamp())
    habit_rows = _habit_proposals(db)
    if any(
        row["status"] == "proposed" and row["created_utc"] > now_s - proposals.DEFAULT_EXPIRY_S for row, _ in habit_rows
    ):
        return "open"
    if any(p.get("subject") == f"habit:{task_id}" and row["created_utc"] > now_s - COOLDOWN_S for row, p in habit_rows):
        return "cooldown"
    if any(utc_to_local(datetime.fromtimestamp(row["created_utc"], UTC), tz).date() == today for row, _ in habit_rows):
        return "daily_limit"
    return "available"


def offer_shrink(db: sqlite3.Connection, task_id: int, *, now: datetime, tz: str) -> OfferResult:
    """Offer a smaller version of one habit: ONE `shrink` proposal, nothing else. Checked again under the write lock."""
    if offer_status(db, task_id, now=now, tz=tz) != "available":
        return OfferResult(offer_status(db, task_id, now=now, tz=tz))
    task = repo.get_task(db, task_id)
    assert task is not None  # noqa: S101 - offer_status found it
    title = sanitise_label(task["title"], max_len=120)
    payload = {
        "title": title,
        "mvv": sanitise_label(TEMPLATES["mvv"].format(title=title), max_len=200),
        "why": TEMPLATES["why"],
        "subject": f"habit:{task_id}",
        "habit": True,
        "questions": [],
    }
    now_s = int(now.timestamp())
    with write_tx(db):
        if offer_status(db, task_id, now=now, tz=tz) != "available":  # another process got here first
            return OfferResult(offer_status(db, task_id, now=now, tz=tz))
        pid = proposals.create_proposal(
            db,
            now_s,
            batch_id=proposals.new_batch_id(),
            origin=ORIGIN,
            kind="shrink",
            payload=payload,
            target_id=task_id,
        )
    return OfferResult("created", pid)
