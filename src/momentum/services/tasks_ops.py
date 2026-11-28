"""Task operations: done (with actual minutes), snooze, reschedule, option proposals, manual add, unwanted mark.

Anything that would move or remove a commitment is a PROPOSAL (`propose_reschedule`, `propose_option`); the user's
own explicit actions (mark done, snooze, mark unwanted, add manually) write directly and are audited as actor `user`.
"""

from __future__ import annotations

import math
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
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "DoneResult",
    "OptionProposal",
    "RescheduleResult",
    "SnoozeOption",
    "SnoozeResult",
    "TaskStateError",
    "acknowledge_instance",
    "add_task_manually",
    "committed_load",
    "mark_done",
    "mark_unwanted",
    "propose_option",
    "propose_reschedule",
    "snooze",
    "snooze_options",
]

_LABELS = {"10m": "10 minutes", "1h": "1 hour", "evening": "This evening", "tomorrow": "Tomorrow morning"}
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
