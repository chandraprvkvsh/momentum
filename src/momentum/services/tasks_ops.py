"""Task operations: done (with actual minutes), snooze, reschedule, option proposals, manual add, unwanted mark.

Anything that would move or remove a commitment is a PROPOSAL (`propose_reschedule`, `propose_option`); the user's
own explicit actions (mark done, snooze, mark unwanted, add manually) write directly and are audited as actor `user`.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal

from momentum.daemon import copy as daemon_copy
from momentum.daemon import snooze as daemon_snooze
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import FixedBlock, PlanTask
from momentum.llm.copy_rules import TEMPLATES
from momentum.llm.injection import sanitise_label
from momentum.planner import capacity, replan
from momentum.planner.placement import fixed_blocks_from_rows, place
from momentum.services import capture, context, proposals
from momentum.timeutil.zones import effective_zone, local_to_utc, utc_to_local

__all__ = [
    "DoneResult",
    "OptionProposal",
    "RescheduleResult",
    "SnoozeOption",
    "SnoozeResult",
    "TaskStateError",
    "acknowledge_instance",
    "add_reminder_manually",
    "add_task_manually",
    "committed_load",
    "drop_tasks",
    "mark_done",
    "mark_unwanted",
    "move_reminder",
    "propose_option",
    "propose_reschedule",
    "restore_tasks",
    "set_due_date",
    "snooze",
    "snooze_options",
    "stop_reminder",
]

_LABELS = {"10m": "10 minutes", "1h": "1 hour", "evening": "This evening", "tomorrow": "Tomorrow morning"}
MAX_BULK = 200
_LOCAL = "%Y-%m-%dT%H:%M"


class TaskStateError(ValueError):
    """The task is not in a state where this action makes sense."""


def _task(db: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = repo.get_task(db, task_id)
    if row is None:
        raise LookupError(f"no task {task_id}")
    return row


def _user_audit(
    db: sqlite3.Connection,
    now_s: int,
    table: str,
    row_id: int,
    action: Literal["insert", "update", "delete"],
    diff: Mapping[str, Any],
) -> None:
    repo.write_audit(db, now_s, table_name=table, row_id=row_id, action=action, actor="user", diff=diff)


# --------------------------------------------------------------------------- manual add, unwanted


def _due_day(value: str) -> str:
    """`value` as a canonical YYYY-MM-DD; every reader of `tasks.due_date` parses it, so nothing else may be stored."""
    raw = value.strip()
    if not _ISO_DAY.match(raw):
        raise ValueError("A due date looks like 2027-01-31.")
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        raise ValueError("That is not a real date.") from None


def add_task_manually(
    db: sqlite3.Connection,
    title: str,
    *,
    now: datetime,
    next_action: str | None = None,
    estimate_min: int | None = None,
    energy: str | None = None,
    priority: int = 2,
    due_date: str | None = None,
    due_time: str | None = None,
) -> int:
    """[Add manually]: a user-authored task (no origin proposal, audited as actor `user`)."""
    clean = sanitise_label(title, max_len=200)
    if not clean:
        raise ValueError("A task needs a title.")
    if estimate_min is not None and not 5 <= estimate_min <= 480:
        raise ValueError("Minutes must be between 5 and 480.")
    due_date = _due_day(due_date) if due_date else None
    now_s = int(now.timestamp())
    with write_tx(db):
        tid = repo.insert_task(
            db,
            now_s,
            title=clean,
            next_action=next_action or clean,
            estimate_min=estimate_min,
            energy=energy,
            priority=priority,
            due_date=due_date,
            due_time=due_time if due_date else None,
        )
        repo.add_task_event(db, tid, "created", "user", now_s, {"manual": True})
        _user_audit(db, now_s, "tasks", tid, "insert", {"title": clean, "manual": True})
    return tid


_WHEN_LOCAL = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})$")


def add_reminder_manually(
    db: sqlite3.Connection, title: str, when_local: str, *, now: datetime, tz: str
) -> tuple[int, bool]:
    """A one-off explicit reminder the user asked for directly (the assistant's approved reminder).

    No model is involved, so it works on an install with no model configured. Idempotent: an active one-off reminder
    with the same title and local time is returned instead of a second row. Returns (reminder_id, created)."""
    clean = sanitise_label(title, max_len=200)
    if not clean:
        raise ValueError("A reminder needs a title.")
    m = _WHEN_LOCAL.match((when_local or "").strip())
    if m is None:
        raise ValueError("A reminder needs a date and time like 2027-01-31T09:30.")
    fire_local = f"{m.group(1)}T{m.group(2)}"
    try:
        datetime.fromisoformat(fire_local)
    except ValueError:
        raise ValueError("That is not a real date and time.") from None
    now_s = int(now.timestamp())
    with write_tx(db):
        row = db.execute(
            "SELECT id FROM reminders WHERE title=? AND fire_local=? AND recurrence_id IS NULL AND active=1 "
            "ORDER BY id LIMIT 1",
            (clean, fire_local),
        ).fetchone()
        if row is not None:
            return int(row[0]), False
        rid = repo.insert_reminder(
            db, now_s, title=clean, fire_local=fire_local, tz=tz, time_mode="floating", **{"class": "explicit"}
        )
        _user_audit(db, now_s, "reminders", rid, "insert", {"title": clean, "manual": True})
    return rid, True


def stop_reminder(db: sqlite3.Connection, reminder_id: int, *, now: datetime) -> bool:
    """The user's own explicit stop: the reminder (repeating or not) is switched off and its open occurrences are
    cancelled. Handled occurrences stay as they were. False when there is no such active reminder."""
    now_s = int(now.timestamp())
    with write_tx(db):
        cur = db.execute("UPDATE reminders SET active=0 WHERE id=? AND active=1", (reminder_id,))
        if cur.rowcount != 1:
            return False
        db.execute(
            "UPDATE reminder_instances SET status='cancelled' WHERE reminder_id=? "
            "AND status IN('pending','claimed','delivered','snoozed')",
            (reminder_id,),
        )
        _user_audit(db, now_s, "reminders", reminder_id, "update", {"active": 0, "manual": True})
    return True


def move_reminder(db: sqlite3.Connection, reminder_id: int, when_local: str, *, now: datetime, tz: str) -> bool:
    """The user's own explicit new time for a one-off reminder. False when there is no such active one-off, or it was
    already handled. ValueError for a time that is not real or has passed."""
    m = _WHEN_LOCAL.match((when_local or "").strip())
    if m is None:
        raise ValueError("A reminder needs a date and time like 2027-01-31T09:30.")
    fire_local = f"{m.group(1)}T{m.group(2)}"
    now_s = int(now.timestamp())
    with write_tx(db):
        row = db.execute(
            "SELECT tz, time_mode FROM reminders WHERE id=? AND active=1 AND recurrence_id IS NULL", (reminder_id,)
        ).fetchone()
        if row is None:
            return False
        zone = effective_zone(row["time_mode"], row["tz"], tz)
        resolved = local_to_utc(datetime.fromisoformat(fire_local), zone)
        due_utc = int(resolved.utc.timestamp())
        if due_utc <= now_s:
            raise ValueError("That time has already passed.")
        found = db.execute("SELECT status FROM reminder_instances WHERE reminder_id=?", (reminder_id,)).fetchall()
        if found and not any(r["status"] in ("pending", "claimed", "delivered", "snoozed") for r in found):
            return False
        db.execute("UPDATE reminders SET fire_local=? WHERE id=?", (fire_local, reminder_id))
        db.execute(
            "UPDATE reminder_instances SET due_local=?, tz=?, due_utc=?, dst_adjusted=?, status='pending', "
            "claimed_utc=NULL, delivered_utc=NULL, late_by_s=NULL, snooze_count=0 WHERE reminder_id=? "
            "AND status IN('pending','claimed','delivered','snoozed')",
            (
                resolved.local.strftime("%Y-%m-%dT%H:%M"),
                zone,
                due_utc,
                int(resolved.dst_adjusted),
                reminder_id,
            ),
        )
        _user_audit(db, now_s, "reminders", reminder_id, "update", {"fire_local": fire_local, "manual": True})
    return True


_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def set_due_date(db: sqlite3.Connection, task_id: int, due_date: str, *, now: datetime) -> bool:
    """The user's own explicit due-date change (the assistant's approved "move X to Thursday"): written directly, no
    model, no proposal, audited as actor `user`. The task must be active. Returns False when it already had that
    date."""
    day = _due_day(due_date or "")
    now_s = int(now.timestamp())
    with write_tx(db):
        task = _task(db, task_id)
        if task["status"] != "active":
            raise TaskStateError(f"task {task_id} is {task['status']}")
        if task["due_date"] == day:
            return False
        repo.update_row(db, "tasks", task_id, {"due_date": day}, now_utc=now_s)
        _user_audit(db, now_s, "tasks", task_id, "update", {"due_date": day, "manual": True})
    return True


def _ids(ids: Sequence[int]) -> list[int]:
    clean = list(dict.fromkeys(ids))
    if not clean or len(clean) > MAX_BULK or any(isinstance(i, bool) or not isinstance(i, int) or i < 1 for i in clean):
        raise ValueError(f"name between 1 and {MAX_BULK} tasks")
    return clean


def drop_tasks(db: sqlite3.Connection, task_ids: Sequence[int], *, now: datetime) -> int:
    """The user's own explicit "delete these tasks": all of them or none. The rows stay with status `dropped`, their
    planned blocks and reminders are switched off, and the `dropped` event keeps what was changed, so `restore_tasks`
    puts back exactly that."""
    ids, now_s = _ids(task_ids), int(now.timestamp())
    with write_tx(db):
        for tid in ids:
            if (status := _task(db, tid)["status"]) != "active":
                raise TaskStateError(f"task {tid} is {status}")
        for tid in ids:
            blocks = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM time_blocks WHERE task_id=? AND status='committed' AND end_utc>?", (tid, now_s)
                )
            ]
            rems = [r["id"] for r in repo.list_reminders(db, task_id=tid, active=1)]
            insts = [
                (r[0], r[1])
                for rid in rems
                for r in db.execute(
                    "SELECT id, status FROM reminder_instances WHERE reminder_id=? "
                    "AND status IN('pending','claimed','delivered','snoozed')",
                    (rid,),
                )
            ]
            for bid in blocks:
                db.execute("UPDATE time_blocks SET status='cancelled', updated_utc=? WHERE id=?", (now_s, bid))
            for rid in rems:
                db.execute("UPDATE reminders SET active=0 WHERE id=?", (rid,))
            for iid, _status in insts:
                db.execute("UPDATE reminder_instances SET status='cancelled' WHERE id=?", (iid,))
            repo.update_row(db, "tasks", tid, {"status": "dropped"}, now_utc=now_s)
            detail = {"manual": True, "blocks": blocks, "reminders": rems, "instances": insts}
            repo.add_task_event(db, tid, "dropped", "user", now_s, detail)
            _user_audit(db, now_s, "tasks", tid, "update", {"status": "dropped", "manual": True})
    return len(ids)


def restore_tasks(db: sqlite3.Connection, task_ids: Sequence[int], *, now: datetime) -> int:
    """Undo `drop_tasks`. A task that is no longer dropped, or was dropped another way, is left alone and not counted. A
    planned block or a reminder time that passed meanwhile stays off: nothing old fires."""
    ids, now_s, n = _ids(task_ids), int(now.timestamp()), 0
    with write_tx(db):
        for tid in ids:
            if _task(db, tid)["status"] != "dropped":
                continue
            row = db.execute(
                "SELECT detail_json FROM task_events WHERE task_id=? AND event='dropped' ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()
            was = json.loads(row[0] or "{}") if row is not None else {}
            if not was.get("manual"):
                continue
            repo.update_row(db, "tasks", tid, {"status": "active"}, now_utc=now_s)
            for bid in was.get("blocks", []):
                db.execute(
                    "UPDATE time_blocks SET status='committed', updated_utc=? WHERE id=? AND status='cancelled' "
                    "AND end_utc>?",
                    (now_s, bid, now_s),
                )
            for rid in was.get("reminders", []):
                db.execute("UPDATE reminders SET active=1 WHERE id=?", (rid,))
            for iid, status in was.get("instances", []):
                back = "pending" if status == "claimed" else status
                db.execute(
                    "UPDATE reminder_instances SET status=? WHERE id=? AND status='cancelled' "
                    "AND (due_utc>? OR ?='delivered')",
                    (back, iid, now_s, back),
                )
            _user_audit(db, now_s, "tasks", tid, "update", {"status": "active", "restored": True})
            n += 1
    return n


def mark_unwanted(db: sqlite3.Connection, task_id: int, *, now: datetime) -> None:
    """The user says they no longer want this task: the only wish that can unlock a `drop` (with 3 slips)."""
    _task(db, task_id)
    with write_tx(db):
        replan.mark_unwanted(db, task_id, int(now.timestamp()))


# --------------------------------------------------------------------------- done


@dataclass(frozen=True, slots=True)
class DoneResult:
    task_id: int
    buffer_before: float
    buffer_after: float
    samples: int
    """Completed tasks that now carry actual minutes (the buffer needs 10)."""


def _samples(db: sqlite3.Connection) -> int:
    return int(
        db.execute("SELECT count(*) FROM tasks WHERE status='done' AND actual_min>0 AND estimate_min>0").fetchone()[0]
    )


def mark_done(db: sqlite3.Connection, task_id: int, *, now: datetime, actual_min: int | None = None) -> DoneResult:
    """Mark a task done, with an optional 'took about' time that feeds the buffer samples."""
    if actual_min is not None and (
        isinstance(actual_min, bool) or not isinstance(actual_min, int) or not 1 <= actual_min <= 1440
    ):
        raise ValueError("actual minutes must be a whole number between 1 and 1440")
    now_s = int(now.timestamp())
    default = context.get_settings(db).buffer_default
    with write_tx(db):
        task = _task(db, task_id)
        if task["status"] != "active":
            raise TaskStateError(f"task {task_id} is {task['status']}")
        before = capacity.buffer_from_conn(db, default)
        repo.add_task_event(db, task_id, "done", "user", now_s, {"actual_min": actual_min})
        if task["recurrence_id"] is not None:
            # a repeating task stays active; this occurrence is acknowledged instead
            for rem in repo.list_reminders(db, task_id=task_id):
                for inst in repo.list_rows(db, "reminder_instances", where={"reminder_id": rem["id"]}):
                    if inst["status"] in ("pending", "delivered", "claimed", "snoozed") and inst["due_utc"] <= now_s:
                        repo.acknowledge_instance(db, inst["id"], now_s)
            _user_audit(db, now_s, "tasks", task_id, "update", {"event": "done", "recurring": True})
        else:
            repo.update_row(
                db,
                "tasks",
                task_id,
                {"status": "done", "completed_utc": now_s, "actual_min": actual_min},
                now_utc=now_s,
            )
            db.execute(
                "UPDATE time_blocks SET status='done', updated_utc=? WHERE task_id=?"
                " AND status IN ('committed','slipped')"
                " AND start_utc<=?",
                (now_s, task_id, now_s),
            )
            db.execute(
                "UPDATE time_blocks SET status='cancelled', updated_utc=? WHERE task_id=? AND status='committed'"
                " AND start_utc>?",
                (now_s, task_id, now_s),
            )
            for rem in repo.list_reminders(db, task_id=task_id, active=1):
                db.execute("UPDATE reminders SET active=0 WHERE id=?", (rem["id"],))
                for inst in repo.list_rows(
                    db, "reminder_instances", where={"reminder_id": rem["id"], "status": "pending"}
                ):
                    repo.set_instance_status(db, inst["id"], "cancelled", from_statuses=("pending",))
            _user_audit(db, now_s, "tasks", task_id, "update", {"status": "done", "actual_min": actual_min})
        after = capacity.buffer_from_conn(db, default)
        samples = _samples(db)
    return DoneResult(task_id, before, after, samples)


def acknowledge_instance(db: sqlite3.Connection, instance_id: int, *, now: datetime) -> bool:
    """The user acknowledges a reminder instance (conditional update; False when it was already resolved)."""
    with write_tx(db):
        return repo.acknowledge_instance(db, instance_id, int(now.timestamp()))


# --------------------------------------------------------------------------- snooze


@dataclass(frozen=True, slots=True)
class SnoozeOption:
    option: str
    label: str
    due_utc: datetime
    due_local: str


@dataclass(frozen=True, slots=True)
class SnoozeResult:
    ok: bool
    snooze_count: int
    escalated: bool
    message: str | None = None


def snooze_options(*, now: datetime, tz: str) -> list[SnoozeOption]:
    out: list[SnoozeOption] = []
    for option in daemon_snooze.SNOOZE_OPTIONS:
        due, local = daemon_snooze.snooze_target(option, now, tz)
        out.append(SnoozeOption(option, _LABELS[option], due, local))
    return out


def snooze(db: sqlite3.Connection, instance_id: int, option: str, *, now: datetime, tz: str) -> SnoozeResult:
    """Snooze with the daemon's own helper. After 3 snoozes the instance becomes an inbox card, not a louder alert."""
    if option not in daemon_snooze.SNOOZE_OPTIONS:
        raise ValueError(f"unknown snooze option {option!r}; expected one of {', '.join(daemon_snooze.SNOOZE_OPTIONS)}")
    ok = daemon_snooze.apply_snooze(db, instance_id, option, int(now.timestamp()), tz)
    row = repo.get_instance(db, instance_id)
    count = 0 if row is None else int(row["snooze_count"])
    escalated = ok and daemon_snooze.needs_inbox_escalation(count)
    return SnoozeResult(ok, count, escalated, daemon_copy.escalation_body() if escalated else None)


# --------------------------------------------------------------------------- option proposals


@dataclass(frozen=True, slots=True)
class OptionProposal:
    proposal_id: int
    kind: str
    converted: bool
    """True when a `drop` was turned into a `shrink` because the gate (3 slips and unwanted) is not met."""


def propose_option(
    db: sqlite3.Connection,
    task_id: int,
    option: str,
    *,
    now: datetime,
    tz: str,
    mvv: str | None = None,
    when: Mapping[str, Any] | None = None,
    next_actions: Sequence[str] | None = None,
    why: str | None = None,
    origin: str = "replan",
    batch_id: str | None = None,
) -> OptionProposal:
    """Create a carry/shrink/defer/split/drop PROPOSAL for a task. A `drop` the gate does not allow becomes `shrink`."""
    task = _task(db, task_id)
    if task["status"] != "active":
        raise TaskStateError(f"task {task_id} is {task['status']}")
    slips, unwanted = replan.slip_count(db, task_id), replan.is_unwanted(db, task_id)
    kind, converted = replan.gate_option(option, slips=slips, unwanted=unwanted)
    payload: dict[str, Any] = {"task_id": task_id, "title": task["title"], "questions": [], "slips": slips}
    if why:
        payload["why"] = why
    if kind == "shrink":
        text = sanitise_label(mvv or task["mvv"] or TEMPLATES["mvv"], max_len=200)
        payload["mvv"] = text or TEMPLATES["mvv"]
    elif kind == "defer":
        res = capture.resolve_spec(capture.domain_when(when), now, tz, context.get_prefs(db))
        if res is None or (res.resolved is None and res.ambiguity is None):
            raise ValueError("A deferral needs a usable day (weekday, relative day or offset).")
        if res.ambiguity is not None:
            payload["questions"].append(capture.ambiguity_question("due", res))
        else:
            payload.update(capture.time_fields(res))
    elif kind == "split":
        steps = [sanitise_label(s, max_len=200) for s in (next_actions or ())]
        if not 1 <= len(steps) <= 2 or not all(steps):
            raise ValueError("A split needs one or two steps.")
        payload["next_actions"] = steps
    now_s = int(now.timestamp())
    with write_tx(db):
        pid = proposals.create_proposal(
            db,
            now_s,
            batch_id=batch_id or proposals.new_batch_id(),
            origin=origin,
            kind=kind,
            payload=payload,
            target_id=task_id,
        )
    return OptionProposal(pid, kind, converted)


# --------------------------------------------------------------------------- reschedule


@dataclass(frozen=True, slots=True)
class RescheduleResult:
    batch_id: str
    proposal_ids: list[int]
    unplaced: list[str]


def committed_load(
    rows: Sequence[sqlite3.Row], tz: str, skip: set[int] | frozenset[int] = frozenset()
) -> dict[date, int]:
    load: dict[date, int] = {}
    for r in rows:
        if r["kind"] == "task" and r["id"] not in skip:
            day = utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), tz).date()
            load[day] = load.get(day, 0) + (r["end_utc"] - r["start_utc"]) // 60
    return load


def propose_reschedule(
    db: sqlite3.Connection,
    task_id: int,
    *,
    now: datetime,
    tz: str,
    when: Mapping[str, Any] | None = None,
) -> RescheduleResult:
    """Reschedule is a proposal, never a move. With a time: a `defer` proposal. Without: placement finds new slots
    and each `time_block` proposal names the committed block it would replace (cancelled only on accept)."""
    task = _task(db, task_id)
    if when is not None:
        batch_id = proposals.new_batch_id()
        res = propose_option(db, task_id, "defer", now=now, tz=tz, when=when, origin="replan", batch_id=batch_id)
        return RescheduleResult(batch_id, [res.proposal_id], [])
    now_s = int(now.timestamp())
    committed = repo.list_time_blocks(db, status="committed")
    mine = [r for r in committed if r["task_id"] == task_id and r["kind"] == "task" and r["end_utc"] > now_s]
    if not mine:
        raise TaskStateError("This task has no upcoming block to reschedule.")
    mine_ids = {r["id"] for r in mine}
    ctx = replan.context_from_conn(db, now, tz, context.get_settings(db))
    fixed: list[FixedBlock] = fixed_blocks_from_rows([r for r in committed if r["id"] not in mine_ids])
    minutes = sum((r["end_utc"] - r["start_utc"]) // 60 for r in mine)
    plan_task = PlanTask(
        id=task_id,
        title=task["title"],
        estimate_min=max(5, math.floor(minutes / ctx.buffer + 1e-9)),
        energy=task["energy"],
        priority=task["priority"],
        created_utc=task["created_utc"],
    )
    result = place(
        [plan_task],
        fixed,
        ctx.availability,
        ctx.cap,
        ctx.buffer,
        ctx.horizon_days,
        now=now,
        tz=tz,
        overrides=ctx.overrides,
        committed_load=committed_load(committed, tz, mine_ids),
        quiet=ctx.quiet,
    )
    batch = proposals.new_batch_id()
    ids: list[int] = []
    # never propose the very slot being replaced as a "new" one
    adds = [b for b in result.adds if not any(int(b.start_utc.timestamp()) == r["start_utc"] for r in mine)]
    with write_tx(db):
        for i, block in enumerate(adds):
            replaced = [r["id"] for r in mine[i : i + 1]]
            if i == len(adds) - 1:
                replaced = [r["id"] for r in mine[i:]]
            payload = {
                "task_id": task_id,
                "title": task["title"],
                "kind": "task",
                "time_mode": "floating",
                "tz": block.tz,
                "start_utc": int(block.start_utc.timestamp()),
                "end_utc": int(block.end_utc.timestamp()),
                "start_local": utc_to_local(block.start_utc, block.tz).strftime(_LOCAL),
                "end_local": utc_to_local(block.end_utc, block.tz).strftime(_LOCAL),
                "replaces_block_ids": replaced,
                "replaces_pinned": any(r["pinned"] for r in mine if r["id"] in replaced),
                "questions": [],
            }
            ids.append(
                proposals.create_proposal(
                    db, now_s, batch_id=batch, origin="replan", kind="time_block", payload=payload, target_id=task_id
                )
            )
    return RescheduleResult(batch, ids, [u.reason for u in result.unplaced])
