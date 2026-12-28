"""Proposals: store, list, accept, reject, accept-all, expiry and the row writers behind `accept`.

The confirm gate: the model and the planner only ever create `proposals` rows. A real row (goal, project, task,
time block, reminder, capacity override, context section) is written only by `accept`, inside one
`BEGIN IMMEDIATE` transaction that first marks the proposal accepted/edited (conditional update) and then writes
the rows with `origin_proposal_id` plus `audit_log` rows (actor `user_confirmed_proposal`). If any write fails the
whole transaction, the decision included, rolls back. The database triggers (`unconfirmed proposal`) are the
second line: they must never fire in normal use.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import Conflict
from momentum.planner import replan
from momentum.planner.conflicts import ReminderSpec, detect_quiet_reminders
from momentum.services import context
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "DEFAULT_EXPIRY_S",
    "GATED_TABLES",
    "AcceptAllRefused",
    "AcceptAllState",
    "AcceptResult",
    "AlreadyDecided",
    "NeedsAnswer",
    "Proposal",
    "ProposalError",
    "accept",
    "accept_all",
    "accept_all_state",
    "conflicts_to_json",
    "create_proposal",
    "expire_batches",
    "fixed_block_conflicts",
    "get_proposal",
    "list_proposals",
    "local_str",
    "new_batch_id",
    "quiet_conflicts",
    "reject",
    "unconfirmed_llm_rows",
]

DEFAULT_EXPIRY_S = 72 * 3600
"""Open proposals older than this are expired by `expire_batches` (an assumption; the plan only says 'batch expiry')."""
GATED_TABLES = ("goals", "projects", "tasks", "time_blocks", "reminders", "capacity_overrides")
_LOCAL = "%Y-%m-%dT%H:%M"
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
_LOCAL_RE = re.compile(r"\d{4}-\d{2}-\d{2}T([01]\d|2[0-3]):[0-5]\d")
_DECIDED = ("accepted", "edited")
Action = Literal["insert", "update", "delete"]


class ProposalError(Exception):
    """A proposal cannot be accepted (or found); nothing was changed."""


class AlreadyDecided(ProposalError):
    """The proposal is not open any more (accepted, edited, rejected or expired)."""


class NeedsAnswer(ProposalError):
    """A blocking clarification question has not been answered yet."""

    def __init__(self, fields: Sequence[str]) -> None:
        super().__init__("Answer the open question first: " + ", ".join(fields))
        self.fields = tuple(fields)


class AcceptAllRefused(ProposalError):
    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("Accept all is not allowed for this batch: " + ", ".join(reasons))
        self.reasons = tuple(reasons)


@dataclass(frozen=True, slots=True)
class Proposal:
    id: int
    batch_id: str
    capture_id: int | None
    origin: str
    kind: str
    payload: dict[str, Any]
    source_quote: str | None
    span: tuple[int, int] | None
    target_id: int | None
    dedupe_of_task_id: int | None
    conflicts: list[dict[str, Any]]
    status: str
    llm_call_id: int | None
    created_utc: int
    decided_utc: int | None


@dataclass(frozen=True, slots=True)
class AcceptResult:
    proposal_id: int
    status: str
    """accepted, edited, or rejected (an unconfirmed duplicate that was skipped)."""
    created: dict[str, list[int]] = field(default_factory=dict)
    skipped_duplicate: bool = False


@dataclass(frozen=True, slots=True)
class AcceptAllState:
    allowed: bool
    reasons: tuple[str, ...] = ()


def new_batch_id() -> str:
    return uuid.uuid4().hex


def _to_proposal(row: sqlite3.Row) -> Proposal:
    span = (
        (row["span_start"], row["span_end"]) if row["span_start"] is not None and row["span_end"] is not None else None
    )
    return Proposal(
        id=row["id"],
        batch_id=row["batch_id"],
        capture_id=row["capture_id"],
        origin=row["origin"],
        kind=row["kind"],
        payload=json.loads(row["payload_json"]),
        source_quote=row["source_quote"],
        span=span,
        target_id=row["target_id"],
        dedupe_of_task_id=row["dedupe_of_task_id"],
        conflicts=json.loads(row["conflicts_json"]) if row["conflicts_json"] else [],
        status=row["status"],
        llm_call_id=row["llm_call_id"],
        created_utc=row["created_utc"],
        decided_utc=row["decided_utc"],
    )


def get_proposal(db: sqlite3.Connection, proposal_id: int) -> Proposal | None:
    row = repo.get_proposal(db, proposal_id)
    return None if row is None else _to_proposal(row)


def list_proposals(
    db: sqlite3.Connection,
    *,
    status: str | None = None,
    batch_id: str | None = None,
    capture_id: int | None = None,
    kind: str | None = None,
) -> list[Proposal]:
    where = {
        k: v
        for k, v in (("status", status), ("batch_id", batch_id), ("capture_id", capture_id), ("kind", kind))
        if v is not None
    }
    return [_to_proposal(r) for r in repo.list_rows(db, "proposals", where=where)]


def conflicts_to_json(conflicts: Sequence[Conflict | Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in conflicts:
        if isinstance(c, Conflict):
            out.append({"kind": c.kind, "detail": c.detail, "ids": list(c.ids)})
        else:
            out.append(dict(c))
    return out


def create_proposal(
    db: sqlite3.Connection,
    now_s: int,
    *,
    batch_id: str,
    origin: str,
    kind: str,
    payload: Mapping[str, Any],
    capture_id: int | None = None,
    source_quote: str | None = None,
    span: tuple[int, int] | None = None,
    target_id: int | None = None,
    dedupe_of_task_id: int | None = None,
    conflicts: Sequence[Conflict | Mapping[str, Any]] = (),
    llm_call_id: int | None = None,
) -> int:
    """Insert one open proposal (the caller owns the transaction). Writes nothing else."""
    return repo.insert_proposal(
        db,
        now_s,
        batch_id=batch_id,
        capture_id=capture_id,
        origin=origin,
        kind=kind,
        payload_json=json.dumps(payload, ensure_ascii=False),
        source_quote=source_quote,
        span_start=None if span is None else span[0],
        span_end=None if span is None else span[1],
        target_id=target_id,
        dedupe_of_task_id=dedupe_of_task_id,
        conflicts_json=json.dumps(conflicts_to_json(conflicts)) if conflicts else None,
        llm_call_id=llm_call_id,
    )


def quiet_conflicts(
    db: sqlite3.Connection, *, fire_utc: datetime, tz: str, title: str, explicit: bool = True
) -> list[Conflict]:
    """Explicit reminders inside quiet hours are flagged (shown at confirm time; they still fire)."""
    settings = context.get_settings(db)
    return detect_quiet_reminders(
        [ReminderSpec(0, fire_utc, explicit, title)], settings.quiet_start, settings.quiet_end, tz
    )


def fixed_block_conflicts(db: sqlite3.Connection, *, at_utc: datetime, tz: str, title: str) -> list[Conflict]:
    """A one-off item whose time falls inside a committed fixed block (a class, a school run) is flagged at confirm
    time. It is never blocked or moved: the person decides."""
    at = int(at_utc.timestamp())
    out: list[Conflict] = []
    for row in repo.list_time_blocks(db, kind="fixed", status="committed"):
        if row["start_utc"] <= at < row["end_utc"]:
            start, end = row["start_local"][11:16], row["end_local"][11:16]
            out.append(
                Conflict(
                    "fixed_block",
                    f"\u2018{title}\u2019 is at the same time as \u2018{row['title']}\u2019 "
                    f"({start} to {end}); keep it?",
                    (int(row["id"]),),
                )
            )
    return out


# --------------------------------------------------------------------------- edits

_STR = "str"
_EDITABLE: dict[str, dict[str, str]] = {
    "task": {
        "title": _STR,
        "next_action": _STR,
        "mvv": _STR,
        "if_then": _STR,
        "estimate_min": "minutes",
        "energy": "energy",
        "priority": "priority",
        "due_date": "date?",
        "due_time": "time?",
        "dedupe_action": "dedupe",
    },
    "reminder": {"title": _STR, "fire_local": "local", "dedupe_action": "dedupe"},
    "goal": {"statement": _STR, "why": _STR, "target_date": "date?", "review_cadence": "cadence"},
    "project": {"title": _STR, "outcome": _STR, "done_definition": _STR},
    "time_block": {"title": _STR, "start_local": "local", "end_local": "local"},
    "context_update": {"section": "section", "text": _STR},
    "capacity_change": {"cap_factor": "factor", "start_date": "date", "end_date": "date"},
    "defer": {"due_date": "date", "due_time": "time?"},
    "shrink": {"mvv": _STR},
    "split": {"next_actions": "steps"},
    "carry": {},
    "drop": {},
}


def _check_edit(kind: str, name: str, value: Any) -> Any:
    rule = _EDITABLE[kind][name]
    bad = ValueError(f"bad value for {name}: {value!r}")
    if rule == _STR:
        if not isinstance(value, str) or not value.strip() or len(value) > (300 if name == "statement" else 200):
            raise bad
        return value.strip()
    if rule == "minutes":
        if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 480:
            raise ValueError("estimate_min must be a whole number of minutes between 5 and 480")
        return value
    if rule == "energy":
        if value not in ("low", "medium", "high", None):
            raise bad
        return value
    if rule == "priority":
        if isinstance(value, bool) or value not in (1, 2, 3):
            raise bad
        return value
    if rule in ("date", "date?"):
        if value is None and rule == "date?":
            return None
        try:
            return date.fromisoformat(str(value)).isoformat()  # canonical: SQL compares these as text
        except ValueError:
            raise bad from None
    if rule in ("time", "time?"):
        if value is None and rule == "time?":
            return None
        if not isinstance(value, str) or not _HHMM.fullmatch(value):
            raise bad
        return value
    if rule == "local":
        if not isinstance(value, str) or not _LOCAL_RE.fullmatch(value):
            raise ValueError(f"{name} must look like YYYY-MM-DDTHH:MM")
        return value
    if rule == "dedupe":
        if value not in ("skip", "create"):
            raise bad
        return value
    if rule == "cadence":
        if value not in ("weekly", "monthly", "quarterly"):
            raise bad
        return value
    if rule == "section":
        if value not in context.SECTIONS:
            raise bad
        return value
    if rule == "factor":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.2 <= float(value) <= 1.0:
            raise ValueError("cap_factor must be between 0.2 and 1.0")
        return float(value)
    if rule == "steps":
        if (
            not isinstance(value, list)
            or not 1 <= len(value) <= 2
            or not all(isinstance(s, str) and s.strip() for s in value)
        ):
            raise ValueError("next_actions must be one or two non-empty steps")
        return [s.strip() for s in value]
    raise bad  # pragma: no cover - every rule is handled above


def _apply_edits(prop: Proposal, edits: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    payload = dict(prop.payload)
    if not edits:
        return payload, []
    allowed = _EDITABLE.get(prop.kind, {})
    unknown = sorted(set(edits) - set(allowed))
    if unknown:
        raise ValueError(f"These fields cannot be edited: {', '.join(unknown)}")
    changed: list[str] = []
    for name, raw in edits.items():
        value = _check_edit(prop.kind, name, raw)
        if payload.get(name) != value:
            payload[name] = value
            changed.append(name)
    if "due_date" in changed and payload.get("due_date") is None:
        payload["due_time"] = None
    if payload.get("due_time") and not payload.get("due_date"):
        raise ValueError("a due time needs a due date")
    zone = str(payload.get("tz") or "UTC")
    if prop.kind == "reminder" and "fire_local" in changed:
        resolved = local_to_utc(datetime.fromisoformat(payload["fire_local"]), zone)
        payload["fire_local"] = resolved.local.strftime(_LOCAL)
        payload["fire_utc"] = int(resolved.utc.timestamp())
        payload["dst_adjusted"] = resolved.dst_adjusted
        payload["conflicts_recomputed"] = True
    if prop.kind == "time_block" and ({"start_local", "end_local"} & set(changed)):
        start = local_to_utc(datetime.fromisoformat(payload["start_local"]), zone)
        end = local_to_utc(datetime.fromisoformat(payload["end_local"]), zone)
        if end.utc <= start.utc:
            raise ValueError("a block must end after it starts")
        payload.update(start_utc=int(start.utc.timestamp()), end_utc=int(end.utc.timestamp()))
        payload["start_local"], payload["end_local"] = start.local.strftime(_LOCAL), end.local.strftime(_LOCAL)
    if changed:
        payload["edited_fields"] = sorted({*payload.get("edited_fields", []), *changed})
    return payload, changed


# --------------------------------------------------------------------------- writers


def _audit(
    db: sqlite3.Connection, now_s: int, table: str, row_id: int, action: Action, prop_id: int, diff: Mapping[str, Any]
) -> None:
    repo.write_audit(
        db,
        now_s,
        table_name=table,
        row_id=row_id,
        action=action,
        actor="user_confirmed_proposal",
        proposal_id=prop_id,
        diff=diff,
    )


def _clamp_estimate(value: Any) -> int | None:
    if value is None:
        return None
    return max(5, min(480, int(value)))


def _insert_recurrence(db: sqlite3.Connection, now_s: int, prop_id: int, rec: Mapping[str, Any]) -> int:
    rid = repo.insert_recurrence(
        db, now_s, rrule=rec["rrule"], dtstart_local=rec["dtstart_local"], tz=rec.get("tz"), time_mode=rec["time_mode"]
    )
    _audit(db, now_s, "recurrences", rid, "insert", prop_id, {"rrule": rec["rrule"]})
    return rid


def _task_for(db: sqlite3.Connection, proposal_id: int | None) -> int | None:
    if proposal_id is None:
        return None
    row = db.execute("SELECT id FROM tasks WHERE origin_proposal_id=?", (proposal_id,)).fetchone()
    return None if row is None else int(row[0])


def _link_dependencies(db: sqlite3.Connection, prop: Proposal, task_id: int) -> None:
    """Edges in both directions: this task waits for its prerequisite, and tasks in the batch wait for this one."""
    wanted: list[tuple[int, int]] = []
    prerequisite = _task_for(db, prop.payload.get("depends_on_proposal_id"))
    if prerequisite is not None:
        wanted.append((task_id, prerequisite))
    for other in list_proposals(db, batch_id=prop.batch_id):
        if other.status in _DECIDED and other.payload.get("depends_on_proposal_id") == prop.id:
            dependent = _task_for(db, other.id)
            if dependent is not None:
                wanted.append((dependent, task_id))
    for dependent, prereq in wanted:
        if (
            dependent != prereq
            and db.execute(
                "SELECT 1 FROM task_deps WHERE task_id=? AND depends_on_id=?", (dependent, prereq)
            ).fetchone()
            is None
        ):
            repo.add_task_dep(db, dependent, prereq)


def _w_task(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    created: dict[str, list[int]] = {}
    rec = p.get("recurrence")
    rec_id = _insert_recurrence(db, now_s, prop.id, rec) if rec else None
    if rec_id is not None:
        created["recurrences"] = [rec_id]
    project_id = p.get("project_id")
    if project_id is None and p.get("project_proposal_id") is not None:
        row = db.execute("SELECT id FROM projects WHERE origin_proposal_id=?", (p["project_proposal_id"],)).fetchone()
        project_id = None if row is None else int(row[0])
    due_date = p.get("due_date")
    tid = repo.insert_task(
        db,
        now_s,
        project_id=project_id,
        title=p["title"],
        next_action=p.get("next_action") or p["title"],
        mvv=p.get("mvv"),
        if_then=p.get("if_then"),
        estimate_min=_clamp_estimate(p.get("estimate_min")),
        energy=p.get("energy"),
        priority=p.get("priority") or 2,
        due_date=due_date,
        due_time=p.get("due_time") if due_date else None,
        due_tz=p.get("due_tz"),
        time_mode=p.get("time_mode") or "floating",
        recurrence_id=rec_id,
        origin_proposal_id=prop.id,
    )
    created["tasks"] = [tid]
    _audit(db, now_s, "tasks", tid, "insert", prop.id, {"title": p["title"]})
    repo.add_task_event(db, tid, "created", "user", now_s, {"proposal_id": prop.id})
    if rec_id is not None and rec is not None:
        rem = repo.insert_reminder(
            db,
            now_s,
            task_id=tid,
            title=p["title"],
            tz=rec.get("tz"),
            time_mode=rec["time_mode"],
            recurrence_id=rec_id,
            origin_proposal_id=prop.id,
            **{"class": "soft"},
        )
        created["reminders"] = [rem]
        _audit(db, now_s, "reminders", rem, "insert", prop.id, {"recurrence": rec["rrule"]})
    _link_dependencies(db, prop, tid)
    return created


def _w_reminder(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    created: dict[str, list[int]] = {}
    rec = p.get("recurrence")
    rec_id = _insert_recurrence(db, now_s, prop.id, rec) if rec else None
    if rec_id is not None:
        created["recurrences"] = [rec_id]
    if rec_id is None and not p.get("fire_local"):
        raise ProposalError("This reminder has no time yet.")
    rem = repo.insert_reminder(
        db,
        now_s,
        title=p["title"],
        fire_local=None if rec_id is not None else p["fire_local"],
        tz=p.get("tz"),
        time_mode=p.get("time_mode") or "floating",
        recurrence_id=rec_id,
        origin_proposal_id=prop.id,
        **{"class": p.get("class") or "explicit"},
    )
    created["reminders"] = [rem]
    _audit(db, now_s, "reminders", rem, "insert", prop.id, {"title": p["title"]})
    return created


def _w_goal(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    gid = repo.insert_goal(
        db,
        now_s,
        statement=p["statement"][:300],
        why=p.get("why"),
        target_date=p.get("target_date"),
        review_cadence=p.get("review_cadence") or "weekly",
        woop_json=json.dumps(p["woop"]) if p.get("woop") else None,
        origin_proposal_id=prop.id,
    )
    _audit(db, now_s, "goals", gid, "insert", prop.id, {"statement": p["statement"][:80]})
    return {"goals": [gid]}


def _w_project(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    goal_id = p.get("goal_id")
    if goal_id is not None and repo.get_goal(db, goal_id) is None:
        raise ProposalError("The goal for this project no longer exists.")
    pid = repo.insert_project(
        db,
        now_s,
        goal_id=goal_id,
        title=p["title"],
        outcome=p.get("outcome"),
        done_definition=p.get("done_definition"),
        origin_proposal_id=prop.id,
    )
    _audit(db, now_s, "projects", pid, "insert", prop.id, {"title": p["title"]})
    return {"projects": [pid]}


def _w_structured(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    return context.write_structured(db, prop, p, now_s)


def _w_time_block(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    if p.get("ics"):  # a calendar import (P13): fixed blocks, update and cancel have their own rules
        from momentum.services import calendar_import

        return calendar_import.write_event(db, prop, p, now_s)
    replaced = [int(i) for i in p.get("replaces_block_ids") or []]
    start, end = int(p["start_utc"]), int(p["end_utc"])
    for row in repo.list_time_blocks(db, status="committed"):
        if row["id"] not in replaced and row["start_utc"] < end and start < row["end_utc"]:
            raise ProposalError(f"This block would overlap a committed block ({row['title']!r}).")
    task_id = p.get("task_id")
    if task_id is not None and repo.get_task(db, task_id) is None:
        task_id = None
    bid = repo.insert_time_block(
        db,
        now_s,
        task_id=task_id,
        title=p["title"],
        start_local=p["start_local"],
        end_local=p["end_local"],
        tz=p["tz"],
        time_mode=p.get("time_mode") or "floating",
        start_utc=start,
        end_utc=end,
        kind=p.get("kind") or "task",
        pinned=int(p.get("pinned") or 0),
        status="committed",
        origin_proposal_id=prop.id,
    )
    _audit(db, now_s, "time_blocks", bid, "insert", prop.id, {"title": p["title"], "start_utc": start})
    for old in replaced:
        cur = db.execute(
            "UPDATE time_blocks SET status='cancelled', updated_utc=? WHERE id=? AND status='committed'", (now_s, old)
        )
        if cur.rowcount == 1:
            _audit(db, now_s, "time_blocks", old, "update", prop.id, {"status": "cancelled", "replaced_by": bid})
    return {"time_blocks": [bid]}


def _w_context(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    context.apply_update(db, p["section"], p["text"], now_s, proposal_id=prop.id)
    row = repo.get_context_section(db, p["section"])
    return {"context_sections": [] if row is None else [row["id"]]}


def _w_capacity(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    cid = repo.insert_capacity_override(
        db,
        start_date=p["start_date"],
        end_date=p["end_date"],
        cap_factor=float(p["cap_factor"]),
        reason=p.get("reason"),
        origin_proposal_id=prop.id,
    )
    _audit(db, now_s, "capacity_overrides", cid, "insert", prop.id, {"cap_factor": p["cap_factor"]})
    return {"capacity_overrides": [cid]}


def _target_task(db: sqlite3.Connection, prop: Proposal) -> sqlite3.Row:
    task = None if prop.target_id is None else repo.get_task(db, prop.target_id)
    if task is None or task["status"] != "active":
        raise ProposalError("The task is no longer active.")
    return task


def _update_task(
    db: sqlite3.Connection, prop: Proposal, now_s: int, task: sqlite3.Row, values: Mapping[str, Any], event: str
) -> None:
    repo.update_row(db, "tasks", task["id"], values, now_utc=now_s)
    repo.add_task_event(db, task["id"], event, "user", now_s, {"proposal_id": prop.id, **values})
    _audit(db, now_s, "tasks", task["id"], "update", prop.id, {"event": event, **values})


def _w_carry(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    task = _target_task(db, prop)
    repo.add_task_event(db, task["id"], "carried", "user", now_s, {"proposal_id": prop.id})
    _audit(db, now_s, "tasks", task["id"], "update", prop.id, {"event": "carried"})
    return {}


def _w_shrink(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    task = _target_task(db, prop)
    estimate = task["estimate_min"]
    values: dict[str, Any] = {"mvv": p["mvv"], "next_action": p["mvv"]}
    if estimate:
        values["estimate_min"] = max(5, (estimate // 2) // 5 * 5)
    _update_task(db, prop, now_s, task, values, "shrunk")
    return {}


def _w_defer(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    task = _target_task(db, prop)
    if not p.get("due_date"):
        raise ProposalError("This deferral has no date yet.")
    values = {"due_date": p["due_date"], "due_time": p.get("due_time"), "due_tz": p.get("due_tz")}
    _update_task(db, prop, now_s, task, values, "deferred")
    return {}


def _w_drop(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    task = _target_task(db, prop)
    slips, unwanted = replan.slip_count(db, task["id"]), replan.is_unwanted(db, task["id"])
    if not replan.drop_allowed(slips, unwanted):
        raise ProposalError(
            "A drop needs 3 slips and the user's own mark that the task is unwanted "
            f"(slips {slips}, unwanted {unwanted})."
        )
    _update_task(db, prop, now_s, task, {"status": "dropped"}, "dropped")
    return {}


def _w_split(db: sqlite3.Connection, prop: Proposal, p: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    task = _target_task(db, prop)
    steps: list[str] = list(p["next_actions"])
    _update_task(db, prop, now_s, task, {"next_action": steps[0]}, "shrunk")
    created: dict[str, list[int]] = {}
    if len(steps) > 1:
        estimate = task["estimate_min"]
        tid = repo.insert_task(
            db,
            now_s,
            project_id=task["project_id"],
            title=steps[1][:200],
            next_action=steps[1],
            estimate_min=None if not estimate else max(5, estimate // 2),
            energy=task["energy"],
            priority=task["priority"],
            due_date=task["due_date"],
            due_time=task["due_time"],
            due_tz=task["due_tz"],
            time_mode=task["time_mode"],
            origin_proposal_id=prop.id,
        )
        created["tasks"] = [tid]
        _audit(db, now_s, "tasks", tid, "insert", prop.id, {"split_from": task["id"]})
        repo.add_task_event(db, tid, "created", "user", now_s, {"proposal_id": prop.id, "split_from": task["id"]})
        repo.add_task_dep(db, tid, task["id"])
    return created


_WRITERS: dict[str, Callable[[sqlite3.Connection, Proposal, dict[str, Any], int], dict[str, list[int]]]] = {
    "task": _w_task,
    "reminder": _w_reminder,
    "goal": _w_goal,
    "project": _w_project,
    "time_block": _w_time_block,
    "context_update": _w_context,
    "capacity_change": _w_capacity,
    "carry": _w_carry,
    "shrink": _w_shrink,
    "defer": _w_defer,
    "drop": _w_drop,
    "split": _w_split,
    "availability_change": _w_structured,
    "preference": _w_structured,
}


# --------------------------------------------------------------------------- accept / reject


def is_duplicate(prop: Proposal) -> bool:
    """A task proposal that matches an active task, or a reminder proposal that matches another reminder (stored or
    earlier in the same batch). Default action 'skip'; `dedupe_action: create` overrides it."""
    return prop.dedupe_of_task_id is not None or (prop.kind == "reminder" and bool(prop.payload.get("dedupe")))


def _blocking(payload: Mapping[str, Any]) -> list[str]:
    return [q["id"] for q in payload.get("questions", []) if q.get("blocking") and not q.get("answered")]


def _accept_in_tx(
    db: sqlite3.Connection, proposal_id: int, now_s: int, edits: Mapping[str, Any] | None
) -> AcceptResult:
    prop = get_proposal(db, proposal_id)
    if prop is None:
        raise ProposalError(f"no proposal {proposal_id}")
    if prop.status != "proposed":
        raise AlreadyDecided(f"proposal {proposal_id} is already {prop.status}")
    payload, changed = _apply_edits(prop, edits)
    open_questions = _blocking(payload)
    if open_questions:
        raise NeedsAnswer(open_questions)
    if is_duplicate(prop) and payload.get("dedupe_action", "skip") != "create":
        if not repo.decide_proposal(db, proposal_id, "rejected", now_s):
            raise AlreadyDecided(f"proposal {proposal_id} is already decided")
        return AcceptResult(proposal_id, "rejected", skipped_duplicate=True)
    status = "edited" if changed else "accepted"
    if changed:
        recompute = bool(payload.pop("conflicts_recomputed", False))
        update: dict[str, Any] = {"payload_json": json.dumps(payload, ensure_ascii=False)}
        if recompute:
            conflicts = quiet_conflicts(
                db,
                fire_utc=datetime.fromtimestamp(payload["fire_utc"], UTC),
                tz=str(payload.get("tz") or "UTC"),
                title=payload["title"],
            )
            update["conflicts_json"] = json.dumps(conflicts_to_json(conflicts)) if conflicts else None
        repo.update_row(db, "proposals", proposal_id, update)
    if not repo.decide_proposal(db, proposal_id, status, now_s):  # type: ignore[arg-type]
        raise AlreadyDecided(f"proposal {proposal_id} is already decided")
    writer = _WRITERS.get(prop.kind)
    if writer is None:  # pragma: no cover - every CHECK kind has a writer
        raise ProposalError(f"cannot accept a {prop.kind} proposal")
    created = writer(db, prop, payload, now_s)
    return AcceptResult(proposal_id, status, created)


def accept(
    db: sqlite3.Connection, proposal_id: int, *, now: datetime, edits: Mapping[str, Any] | None = None
) -> AcceptResult:
    """Accept (or accept with edits) one open proposal and write its rows, all in one transaction."""
    now_s = int(now.timestamp())
    with write_tx(db):
        return _accept_in_tx(db, proposal_id, now_s, edits)


def reject(db: sqlite3.Connection, proposal_id: int, *, now: datetime) -> bool:
    """Reject an open proposal. Writes nothing else. False when it was already decided."""
    with write_tx(db):
        return repo.decide_proposal(db, proposal_id, "rejected", int(now.timestamp()))


def accept_all_state(db: sqlite3.Connection, batch_id: str) -> AcceptAllState:
    """Accept-all is allowed only when no open item is a paste, flagged, in conflict, a duplicate, a decompose
    suggestion or waiting for an answer."""
    open_ = list_proposals(db, batch_id=batch_id, status="proposed")
    if not open_:
        return AcceptAllState(False, ("empty",))
    reasons: set[str] = set()
    for p in open_:
        if p.capture_id is not None:
            cap = repo.get_capture(db, p.capture_id)
            if cap is not None and cap["is_paste"]:
                reasons.add("paste")
        if p.payload.get("capture_flagged"):
            reasons.add("flagged")
        if p.conflicts:
            reasons.add("conflict")
        if is_duplicate(p):
            reasons.add("duplicate")
        if p.origin == "decompose" or p.payload.get("suggested"):
            reasons.add("suggested")
        if _blocking(p.payload):
            reasons.add("unanswered")
    return AcceptAllState(not reasons, tuple(sorted(reasons)))


def accept_all(db: sqlite3.Connection, batch_id: str, *, now: datetime) -> list[AcceptResult]:
    """Accept every open proposal of a batch in one transaction (all or nothing), if the batch allows it."""
    state = accept_all_state(db, batch_id)
    if not state.allowed:
        raise AcceptAllRefused(state.reasons)
    now_s = int(now.timestamp())
    with write_tx(db):
        return [_accept_in_tx(db, p.id, now_s, None) for p in list_proposals(db, batch_id=batch_id, status="proposed")]


def expire_batches(db: sqlite3.Connection, *, now: datetime, max_age_s: int = DEFAULT_EXPIRY_S) -> int:
    """Expire open proposals older than `max_age_s`. Returns how many were expired."""
    now_s = int(now.timestamp())
    cutoff = now_s - max_age_s
    expired = 0
    with write_tx(db):
        for row in repo.list_rows(db, "proposals", where={"status": "proposed"}):
            if row["created_utc"] <= cutoff and repo.decide_proposal(db, row["id"], "expired", now_s):
                expired += 1
    return expired


# --------------------------------------------------------------------------- the audit query


def unconfirmed_llm_rows(db: sqlite3.Connection) -> int:
    """Rows that came through the confirm path without an accepted proposal behind them. Must be 0.

    Counts, per gated table, (a) rows citing a proposal that is not accepted/edited, and (b) rows the service layer
    inserted as `user_confirmed_proposal` that carry no `origin_proposal_id`.
    """
    total = 0
    for table in GATED_TABLES:
        total += int(
            db.execute(
                f"SELECT count(*) FROM {table} t WHERE t.origin_proposal_id IS NOT NULL AND "  # noqa: S608
                "(SELECT status FROM proposals WHERE id=t.origin_proposal_id) NOT IN ('accepted','edited')"
            ).fetchone()[0]
        )
        total += int(
            db.execute(
                f"SELECT count(*) FROM {table} t WHERE t.origin_proposal_id IS NULL AND t.id IN "  # noqa: S608
                "(SELECT row_id FROM audit_log WHERE table_name=? AND action='insert'"
                " AND actor='user_confirmed_proposal')",
                (table,),
            ).fetchone()[0]
        )
    return total


def local_str(utc: datetime, tz: str) -> str:
    """`YYYY-MM-DDTHH:MM` wall time of an instant in `tz` (shared by plan and tasks_ops)."""
    return utc_to_local(utc, tz).strftime(_LOCAL)
