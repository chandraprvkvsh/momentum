"""The focus score and reason codes behind "What matters today" (ADDENDUM-3 D1).

Code computes everything here. Each active task gets reason codes, each code is a fact (a date, a count, a flag) with
a fixed weight, and the score is the sum of the weights. The score only orders the list; it is never shown. The model
may reorder inside the code's top 5 (`reorder`), it never ranks on its own and never adds an item.

Reason codes and default weights (design choices, UNVERIFIED as evidence; tunable through the `focus_weights` setting):
`due_soon` 40/30/20 (today, tomorrow, in 2 days; an earlier date counts as today), `infeasible_soon` 35,
`unblocks` 10 per active dependent up to 30, `goal_link` 10 (+10 when the goal has seen no user activity for 14 days;
only one small action per goal carries that +10), `carried` 10 (carried or slipped at least twice), `priority`
20/10/0. `waiting_on_prereq` removes a task from the list. `pinned` (a committed block today) goes first, unscored.

The list holds at most 3 items counting pinned ones, and every scored item must fit in what is left of today's cap.
Ties break by due date, then creation time, then id.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.interfaces import PlanTask
from momentum.planner import capacity, replan
from momentum.planner.conflicts import needed_minutes
from momentum.planner.placement import fixed_blocks_from_rows, place
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "DEFAULT_WEIGHTS",
    "LIST_LIMIT",
    "POOL_SIZE",
    "REASON_CODES",
    "WEIGHTS_KEY",
    "FocusItem",
    "FocusList",
    "FocusTask",
    "Reason",
    "load",
    "load_weights",
    "not_today_ids",
    "rank",
    "reason_text",
    "reorder",
    "task_touch_times",
]

REASON_CODES = (
    "due_soon",
    "infeasible_soon",
    "unblocks",
    "goal_link",
    "carried",
    "priority",
    "waiting_on_prereq",
    "pinned",
)
DEFAULT_WEIGHTS: Mapping[str, int] = {
    "due_today": 40,
    "due_tomorrow": 30,
    "due_in_2": 20,
    "infeasible_soon": 35,
    "unblocks_each": 10,
    "unblocks_max": 30,
    "goal_link": 10,
    "goal_untouched": 10,
    "carried": 10,
    "priority_1": 20,
    "priority_2": 10,
    "priority_3": 0,
}
WEIGHTS_KEY = "focus_weights"
LIST_LIMIT = 3
POOL_SIZE = 5
GOAL_UNTOUCHED_DAYS = 14
CARRIED_MIN = 2
INFEASIBLE_HORIZON_DAYS = 14
TOUCH_EVENTS = frozenset({"done", "rescheduled", "shrunk", "deferred", "carried", "snoozed", "dropped"})
"""Task events that count as the person touching a goal. `created` and system `slipped` do not."""
_PRIORITY_TEXT = {1: "high priority", 2: "normal priority", 3: "low priority"}


@dataclass(frozen=True, slots=True)
class FocusTask:
    """One task as the pure ranking sees it (no database)."""

    id: int
    title: str
    priority: int = 2
    due_date: date | None = None
    estimate_min: int = 30
    created_utc: int = 0
    has_goal: bool = False
    goal_untouched_days: int | None = None
    slip_count: int = 0
    unmet_deps: int = 0
    dependents: int = 0
    infeasible: bool = False
    pinned_start_utc: int | None = None
    pinned_minutes: int | None = None
    pinned_label: str = ""


@dataclass(frozen=True, slots=True)
class Reason:
    """A code, the points it adds and the facts it rests on (numbers and dates only)."""

    code: str
    points: int
    facts: tuple[tuple[str, int | str], ...] = ()


@dataclass(frozen=True, slots=True)
class FocusItem:
    task_id: int
    title: str
    score: int
    reasons: tuple[Reason, ...]
    need_min: int
    estimate_min: int
    priority: int
    due_date: date | None
    dependents: int = 0
    pinned: bool = False
    start_utc: int | None = None
    pinned_minutes: int | None = None


@dataclass(frozen=True, slots=True)
class FocusList:
    pinned: tuple[FocusItem, ...]
    ranked: tuple[FocusItem, ...]
    """Every eligible, unpinned task in code order."""
    pool: tuple[FocusItem, ...]
    """The code's top 5 of `ranked`: the only items the model may reorder."""
    shown: tuple[FocusItem, ...]
    """Pinned first, then ranked items that fit what is left of the cap; at most `limit` in all."""
    waiting: tuple[int, ...]
    cap_min: int
    committed_min: int
    remaining_min: int
    limit: int = LIST_LIMIT


# --------------------------------------------------------------------------- weights


def _merged(weights: Mapping[str, Any] | None) -> dict[str, int]:
    out = dict(DEFAULT_WEIGHTS)
    for key, value in (weights or {}).items():
        if key in DEFAULT_WEIGHTS and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100:
            out[key] = value
    return out


def load_weights(conn: sqlite3.Connection) -> dict[str, int]:
    """Defaults overlaid with valid values from the `focus_weights` setting (anything else is ignored)."""
    stored = repo.get_setting(conn, WEIGHTS_KEY, {})
    return _merged(stored if isinstance(stored, Mapping) else {})


# --------------------------------------------------------------------------- pure ranking


def _reasons(task: FocusTask, today: date, w: Mapping[str, int]) -> tuple[Reason, ...]:
    out: list[Reason] = []
    if task.due_date is not None:
        days = (task.due_date - today).days
        pts = w["due_today"] if days <= 0 else {1: w["due_tomorrow"], 2: w["due_in_2"]}.get(days, 0)
        if pts:
            out.append(Reason("due_soon", pts, (("days", days), ("date", task.due_date.isoformat()))))
    if task.infeasible:
        out.append(Reason("infeasible_soon", w["infeasible_soon"]))
    if task.dependents > 0:
        out.append(
            Reason(
                "unblocks", min(w["unblocks_each"] * task.dependents, w["unblocks_max"]), (("count", task.dependents),)
            )
        )
    if task.has_goal:
        if task.goal_untouched_days is not None and task.goal_untouched_days >= GOAL_UNTOUCHED_DAYS:
            out.append(
                Reason(
                    "goal_link",
                    w["goal_link"] + w["goal_untouched"],
                    (("untouched_days", task.goal_untouched_days),),
                )
            )
        else:
            out.append(Reason("goal_link", w["goal_link"]))
    if task.slip_count >= CARRIED_MIN:
        out.append(Reason("carried", w["carried"], (("times", task.slip_count),)))
    prio = w.get(f"priority_{task.priority}", 0)
    if prio:
        out.append(Reason("priority", prio, (("level", task.priority),)))
    return tuple(out)


def reason_text(reason: Reason) -> str:
    """The neutral phrase for one reason code, built from its facts (no scores, no shame words)."""
    facts = dict(reason.facts)
    if reason.code == "due_soon":
        days = int(facts["days"])
        if days < 0:
            return f"due earlier ({facts['date']})"
        return {0: "due today", 1: "due tomorrow"}.get(days, f"due in {days} days")
    if reason.code == "infeasible_soon":
        return "may not fit before its date"
    if reason.code == "unblocks":
        return f"unblocks {facts['count']}"
    if reason.code == "goal_link":
        if "untouched_days" in facts:
            return f"goal untouched {int(facts['untouched_days']) // 7} weeks"
        return "part of a goal"
    if reason.code == "carried":
        return f"carried {facts['times']} times"
    if reason.code == "priority":
        return _PRIORITY_TEXT.get(int(facts["level"]), "priority set")
    if reason.code == "pinned":
        label = str(facts.get("start", ""))
        return f"planned at {label}" if label else "already planned today"
    return reason.code.replace("_", " ")


def _need(task: FocusTask, buffer: float) -> int:
    return needed_minutes(task.estimate_min, buffer)


def _item(task: FocusTask, today: date, buffer: float, w: Mapping[str, int]) -> FocusItem:
    reasons = _reasons(task, today, w)
    return FocusItem(
        task.id,
        task.title,
        sum(r.points for r in reasons),
        reasons,
        _need(task, buffer),
        task.estimate_min,
        task.priority,
        task.due_date,
        task.dependents,
    )


def _pinned_item(task: FocusTask, buffer: float) -> FocusItem:
    minutes = int(task.pinned_minutes or 0)
    reason = Reason("pinned", 0, (("start", task.pinned_label), ("minutes", minutes)))
    return FocusItem(
        task.id,
        task.title,
        0,
        (reason,),
        minutes,
        task.estimate_min,
        task.priority,
        task.due_date,
        task.dependents,
        pinned=True,
        start_utc=task.pinned_start_utc,
        pinned_minutes=minutes,
    )


def _select(
    pinned: Sequence[FocusItem], order: Iterable[FocusItem], remaining: int, limit: int
) -> tuple[FocusItem, ...]:
    out = list(pinned)[:limit]
    room = remaining
    for item in order:
        if len(out) >= limit:
            break
        if item.need_min <= room:
            out.append(item)
            room -= item.need_min
    return tuple(out)


def rank(
    tasks: Iterable[FocusTask],
    *,
    today: date,
    cap_min: int,
    committed_min: int,
    buffer: float,
    weights: Mapping[str, Any] | None = None,
    limit: int = LIST_LIMIT,
    pool: int = POOL_SIZE,
) -> FocusList:
    """The focus list from plain inputs. Deterministic: input order never matters."""
    w = _merged(weights)
    seen: set[int] = set()
    pinned: list[FocusTask] = []
    scored: list[FocusTask] = []
    waiting: list[int] = []
    for task in tasks:
        if task.id in seen:
            continue
        seen.add(task.id)
        if task.pinned_minutes is not None:
            pinned.append(task)
        elif task.unmet_deps > 0:
            waiting.append(task.id)
        else:
            scored.append(task)
    pinned_items = tuple(_pinned_item(t, buffer) for t in sorted(pinned, key=lambda t: (t.pinned_start_utc or 0, t.id)))
    created = {t.id: t.created_utc for t in scored}
    items = [_item(t, today, buffer, w) for t in scored]
    items.sort(key=lambda i: (-i.score, i.due_date or date.max, created[i.task_id], i.task_id))
    remaining = max(cap_min - committed_min, 0)
    return FocusList(
        pinned=pinned_items,
        ranked=tuple(items),
        pool=tuple(items[:pool]),
        shown=_select(pinned_items, items, remaining, limit),
        waiting=tuple(sorted(waiting)),
        cap_min=cap_min,
        committed_min=committed_min,
        remaining_min=remaining,
        limit=limit,
    )


def reorder(focus: FocusList, ids: Iterable[int], limit: int | None = None) -> tuple[FocusItem, ...]:
    """The shown list after a model suggestion: ids inside the code's top 5 move to the front in the given order.

    Unknown ids, ids outside the pool, waiting tasks and duplicates are ignored. Pinned items stay first, nothing is
    added, and the same size and cap rules apply, so the model cannot change which tasks are eligible.
    """
    by_id = {i.task_id: i for i in focus.pool}
    moved: list[FocusItem] = []
    taken: set[int] = set()
    for tid in ids:
        if tid in by_id and tid not in taken:
            moved.append(by_id[tid])
            taken.add(tid)
    order = [*moved, *(i for i in focus.pool if i.task_id not in taken), *focus.ranked[len(focus.pool) :]]
    return _select(focus.pinned, order, focus.remaining_min, focus.limit if limit is None else limit)


# --------------------------------------------------------------------------- facts from the database


def task_touch_times(conn: sqlite3.Connection) -> dict[int, int]:
    """Last time (UTC seconds) the person touched each task: a done, carry, shrink, defer, snooze, reschedule or drop.

    A "not today" deferral is a way of looking away for one day, so it does not count as touching.
    """
    last: dict[int, int] = {}
    for row in repo.list_rows(conn, "task_events"):
        if row["event"] not in TOUCH_EVENTS:
            continue
        if row["event"] == "deferred" and row["detail_json"]:
            detail = json.loads(row["detail_json"])
            if isinstance(detail, dict) and "not_today" in detail:
                continue
        last[row["task_id"]] = max(last.get(row["task_id"], 0), int(row["created_utc"]))
    for row in repo.list_rows(conn, "tasks"):
        if row["completed_utc"] is not None:
            last[row["id"]] = max(last.get(row["id"], 0), int(row["completed_utc"]))
    return last


def not_today_ids(conn: sqlite3.Connection, day: str) -> set[int]:
    out: set[int] = set()
    for row in repo.list_rows(conn, "task_events", where={"event": "deferred"}):
        if row["detail_json"]:
            detail = json.loads(row["detail_json"])
            if isinstance(detail, dict) and detail.get("not_today") == day:
                out.add(row["task_id"])
    return out


def _slip_counts(conn: sqlite3.Connection) -> dict[int, int]:
    counts: dict[int, int] = {}
    for row in repo.list_rows(conn, "task_events"):
        if row["event"] in ("slipped", "carried"):
            counts[row["task_id"]] = counts.get(row["task_id"], 0) + 1
    return counts


def _infeasible_ids(
    conn: sqlite3.Connection, ctx: replan.PlanContext, tasks: Sequence[sqlite3.Row], deps: Mapping[int, list[int]]
) -> set[int]:
    """Tasks `detect_insufficient_time` says no longer fit before their date (placement over the next 14 days).

    Without availability windows nothing is known about free time, so nothing is flagged.
    """
    if not ctx.availability:
        return set()
    today = utc_to_local(ctx.now, ctx.tz).date()
    now_s = int(ctx.now.timestamp())
    committed = repo.list_time_blocks(conn, status="committed")
    scheduled = {r["task_id"] for r in committed if r["kind"] == "task" and r["task_id"] and r["end_utc"] > now_s}
    ids = {r["id"] for r in tasks}
    plan_tasks = [
        PlanTask(
            id=r["id"],
            title=r["title"],
            estimate_min=r["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
            energy=r["energy"],
            priority=r["priority"],
            due_date=date.fromisoformat(r["due_date"]),
            depends_on=tuple(sorted(d for d in deps.get(r["id"], []) if d in ids)),
            created_utc=r["created_utc"],
        )
        for r in tasks
        if r["due_date"]
        and r["id"] not in scheduled
        and date.fromisoformat(r["due_date"]) <= today + timedelta(days=INFEASIBLE_HORIZON_DAYS - 1)
    ]
    if not plan_tasks:
        return set()
    load: dict[date, int] = {}
    for r in committed:
        if r["kind"] == "task":
            day = utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), ctx.tz).date()
            load[day] = load.get(day, 0) + (r["end_utc"] - r["start_utc"]) // 60
    result = place(
        plan_tasks,
        fixed_blocks_from_rows(committed),
        ctx.availability,
        ctx.cap,
        ctx.buffer,
        INFEASIBLE_HORIZON_DAYS,
        now=ctx.now,
        tz=ctx.tz,
        overrides=ctx.overrides,
        committed_load=load,
        quiet=ctx.quiet,
    )
    return {i for c in result.conflicts if c.kind == "insufficient_time" for i in c.ids}


def load(
    conn: sqlite3.Connection,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
    *,
    weights: Mapping[str, Any] | None = None,
) -> FocusList:
    """Read the facts from the database and rank. Writes nothing."""
    held = settings or Settings()
    ctx = replan.context_from_conn(conn, now, tz, held)
    today = utc_to_local(now, tz).date()
    day = today.isoformat()
    all_tasks = {r["id"]: r for r in repo.list_rows(conn, "tasks")}
    eligible = [r for r in all_tasks.values() if r["status"] == "active" and r["recurrence_id"] is None]

    deps: dict[int, list[int]] = {}
    dependents: dict[int, int] = {}
    for d in repo.list_rows(conn, "task_deps", order_by="task_id"):
        deps.setdefault(d["task_id"], []).append(d["depends_on_id"])
        dependent = all_tasks.get(d["task_id"])
        if dependent is not None and dependent["status"] == "active":
            dependents[d["depends_on_id"]] = dependents.get(d["depends_on_id"], 0) + 1
    unmet = {
        tid: sum(
            1 for dep in ds if (all_tasks.get(dep) is not None and all_tasks[dep]["status"] in ("active", "someday"))
        )
        for tid, ds in deps.items()
    }

    block_rows = [
        r
        for r in repo.list_time_blocks(conn, status="committed")
        if r["kind"] == "task" and utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), tz).date() == today
    ]
    committed_min = sum((r["end_utc"] - r["start_utc"]) // 60 for r in block_rows)
    pinned: dict[int, tuple[int, int, str]] = {}
    for r in block_rows:
        tid = r["task_id"]
        task = all_tasks.get(tid) if tid is not None else None
        if task is None or task["status"] != "active" or task["recurrence_id"] is not None:
            continue
        start, minutes, label = pinned.get(tid, (r["start_utc"], 0, ""))
        if r["start_utc"] <= start:
            start, label = (
                r["start_utc"],
                utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), tz).strftime("%H:%M"),
            )
        pinned[tid] = (start, minutes + (r["end_utc"] - r["start_utc"]) // 60, label)

    skip = not_today_ids(conn, day)
    candidates = [r for r in eligible if r["id"] in pinned or r["id"] not in skip]
    free_rows = [r for r in candidates if r["id"] not in pinned and unmet.get(r["id"], 0) == 0]

    projects = {p["id"]: p for p in repo.list_rows(conn, "projects")}
    goals = {g["id"]: g for g in repo.list_rows(conn, "goals") if g["status"] == "active"}
    touch = task_touch_times(conn)
    goal_of: dict[int, int] = {}
    goal_touch: dict[int, int] = {}
    for tid, row in all_tasks.items():
        project = projects.get(row["project_id"]) if row["project_id"] is not None else None
        if project is not None and project["goal_id"] in goals:
            goal_of[tid] = project["goal_id"]
            goal_touch[project["goal_id"]] = max(goal_touch.get(project["goal_id"], 0), touch.get(tid, 0))
    untouched_days: dict[int, int] = {}
    for gid, g in goals.items():
        last = max(goal_touch.get(gid, 0), int(g["created_utc"]))
        untouched_days[gid] = (today - utc_to_local(datetime.fromtimestamp(last, UTC), tz).date()).days
    carrier: dict[int, int] = {}  # goal id -> the one small action that carries the untouched-goal reason
    for gid in goals:
        if untouched_days[gid] < GOAL_UNTOUCHED_DAYS:
            continue
        mine = [r for r in free_rows if goal_of.get(r["id"]) == gid]
        if mine:
            best = min(
                mine,
                key=lambda r: (
                    r["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
                    r["due_date"] or "9999-12-31",
                    r["created_utc"],
                    r["id"],
                ),
            )
            carrier[gid] = best["id"]

    slips = _slip_counts(conn)
    infeasible = _infeasible_ids(conn, ctx, free_rows, deps)
    focus_tasks: list[FocusTask] = []
    for r in candidates:
        tid = r["id"]
        gid = goal_of.get(tid)
        pin = pinned.get(tid)
        focus_tasks.append(
            FocusTask(
                id=tid,
                title=r["title"],
                priority=r["priority"],
                due_date=date.fromisoformat(r["due_date"]) if r["due_date"] else None,
                estimate_min=r["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
                created_utc=r["created_utc"],
                has_goal=gid is not None,
                goal_untouched_days=untouched_days.get(gid) if gid is not None and carrier.get(gid) == tid else None,
                slip_count=slips.get(tid, 0),
                unmet_deps=unmet.get(tid, 0),
                dependents=dependents.get(tid, 0),
                infeasible=tid in infeasible,
                pinned_start_utc=pin[0] if pin else None,
                pinned_minutes=pin[1] if pin else None,
                pinned_label=pin[2] if pin else "",
            )
        )
    cap_min = math.floor(capacity.daily_capacity(today, ctx.cap, ctx.overrides) + 1e-9)
    return rank(
        focus_tasks,
        today=today,
        cap_min=cap_min,
        committed_min=committed_min,
        buffer=ctx.buffer,
        weights=weights if weights is not None else load_weights(conn),
    )
