"""Planning services: schedule proposals, today and week views, the morning menu, interruptions, decompose.

Placement (`planner.place`) is additions-only: it never moves or removes a block. Here its output becomes `time_block`
PROPOSALS; blocks are written only when a proposal is accepted (see `proposals`). The only direct write in this module
is `sweep` (a past, not-done task block becomes `slipped`; times are never touched).
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM, FixedBlock, PlanTask
from momentum.llm import tasks as llm_tasks
from momentum.llm.tasks import INVALID_MESSAGE
from momentum.llm.validate import RankCandidate, ReplanInput, fallback_ids
from momentum.planner import capacity, replan
from momentum.planner import focus as focus_planner
from momentum.planner.placement import fixed_blocks_from_rows, place
from momentum.services import context, proposals, tasks_ops
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "DayView",
    "DecomposeOutcome",
    "MenuResult",
    "ScheduleResult",
    "TodayView",
    "UnplacedView",
    "decompose_goal",
    "morning_menu",
    "plan_today",
    "propose_interruption",
    "propose_schedule",
    "schedule_batch_info",
    "sweep",
    "today_view",
    "week_view",
]

_LOCAL = "%Y-%m-%dT%H:%M"
_PRIORITY = {1: "high", 2: "normal", 3: "low"}


# --------------------------------------------------------------------------- schedule proposals


@dataclass(frozen=True, slots=True)
class UnplacedView:
    task_id: int
    title: str
    reason: str


@dataclass(slots=True)
class ScheduleResult:
    batch_id: str
    proposal_ids: list[int] = field(default_factory=list)
    unplaced: list[UnplacedView] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)


def _block_payload(task: sqlite3.Row, start: datetime, end: datetime, tz: str, **extra: Any) -> dict[str, Any]:
    return {
        "task_id": task["id"],
        "title": task["title"],
        "kind": "task",
        "time_mode": "floating",
        "tz": tz,
        "start_utc": int(start.timestamp()),
        "end_utc": int(end.timestamp()),
        "start_local": utc_to_local(start, tz).strftime(_LOCAL),
        "end_local": utc_to_local(end, tz).strftime(_LOCAL),
        "minutes": int((end - start).total_seconds() // 60),
        "questions": [],
        **extra,
    }


def _open_block_targets(db: sqlite3.Connection) -> set[int]:
    return {
        int(p.payload["task_id"])
        for p in proposals.list_proposals(db, status="proposed", kind="time_block")
        if p.payload.get("task_id") is not None
    }


def _plan_tasks(db: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[PlanTask]:
    ids = {r["id"] for r in rows}
    deps: dict[int, list[int]] = {}
    for r in repo.list_rows(db, "task_deps", order_by="task_id"):
        if r["task_id"] in ids and r["depends_on_id"] in ids:
            deps.setdefault(r["task_id"], []).append(r["depends_on_id"])
    out: list[PlanTask] = []
    for r in rows:
        out.append(
            PlanTask(
                id=r["id"],
                title=r["title"],
                estimate_min=r["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
                energy=r["energy"],
                priority=r["priority"],
                due_date=date.fromisoformat(r["due_date"]) if r["due_date"] else None,
                depends_on=tuple(sorted(deps.get(r["id"], []))),
                created_utc=r["created_utc"],
            )
        )
    return out


def propose_schedule(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
    task_ids: Sequence[int] | None = None,
    horizon_days: int = 7,
) -> ScheduleResult:
    """Placement over active, unscheduled tasks, as `time_block` proposals (additions only) plus the unplaced list."""
    settings = settings or context.get_settings(db)
    now_s = int(now.timestamp())
    committed = repo.list_time_blocks(db, status="committed")
    scheduled = {r["task_id"] for r in committed if r["kind"] == "task" and r["task_id"] and r["end_utc"] > now_s}
    skip = scheduled | _open_block_targets(db)
    rows = [
        r
        for r in repo.list_tasks(db, status="active")
        if r["recurrence_id"] is None and r["id"] not in skip and (task_ids is None or r["id"] in task_ids)
    ]
    ctx = replan.context_from_conn(db, now, tz, settings)
    result = place(
        _plan_tasks(db, rows),
        fixed_blocks_from_rows(committed),
        ctx.availability,
        ctx.cap,
        ctx.buffer,
        horizon_days,
        now=now,
        tz=tz,
        overrides=ctx.overrides,
        committed_load=tasks_ops.committed_load(committed, tz),
        quiet=ctx.quiet,
    )
    by_id = {r["id"]: r for r in rows}
    batch = proposals.new_batch_id()
    out = ScheduleResult(batch)
    out.unplaced = [
        UnplacedView(u.task_id, by_id[u.task_id]["title"], u.reason) for u in result.unplaced if u.task_id in by_id
    ]
    out.conflicts = proposals.conflicts_to_json(result.conflicts)
    with write_tx(db):
        for block in result.adds:
            task = by_id[block.task_id]
            related = [c for c in result.conflicts if block.task_id in c.ids]
            out.proposal_ids.append(
                proposals.create_proposal(
                    db,
                    now_s,
                    batch_id=batch,
                    origin="schedule",
                    kind="time_block",
                    payload=_block_payload(task, block.start_utc, block.end_utc, block.tz),
                    target_id=task["id"],
                    conflicts=related,
                )
            )
        if out.proposal_ids or out.unplaced:
            repo.set_setting(
                db,
                f"schedule_info:{batch}",
                {
                    "unplaced": [{"task_id": u.task_id, "title": u.title, "reason": u.reason} for u in out.unplaced],
                    "conflicts": out.conflicts,
                    "created_utc": now_s,
                },
                now_s,
            )
    return out


MAX_DAY_CANDIDATES = 10


def plan_today(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
    task_ids: Sequence[int] | None = None,
) -> ScheduleResult:
    """'Plan my day': one batch of proposed additions for TODAY only (ADDENDUM-3 D3). Nothing is committed.

    Without `task_ids` the candidates are today's focus list plus the eligible tasks due today (at most 10), so a task
    waiting on a prerequisite or set aside with 'Not today' is never planned. With `task_ids` (the person asked for
    exactly these) only those are considered; the caller checks they are in today's list. Placement keeps every rule:
    additions only, the daily cap, quiet hours, transitions, committed blocks never touched. Tasks that already have a
    block or an open proposal are skipped, so running it twice does not stack duplicates.
    """
    settings = settings or context.get_settings(db)
    if task_ids is None:
        focus = focus_planner.load(db, now, tz, settings)
        today = utc_to_local(now, tz).date()
        ids = [i.task_id for i in focus.shown if not i.pinned]
        ids += [
            i.task_id for i in focus.ranked if i.due_date is not None and i.due_date <= today and i.task_id not in ids
        ]
        task_ids = ids[:MAX_DAY_CANDIDATES]
    return propose_schedule(db, now=now, tz=tz, settings=settings, task_ids=list(task_ids), horizon_days=1)


def schedule_batch_info(db: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    """What a schedule batch could not place and which conflicts were seen (stored when it was proposed)."""
    info = repo.get_setting(db, f"schedule_info:{batch_id}", None)
    return dict(info) if info else {"unplaced": [], "conflicts": []}


# --------------------------------------------------------------------------- views


@dataclass(slots=True)
class TodayView:
    plan: replan.DailyPlan
    top: list[int]
    top_reason: str
    used_fallback: bool
    unread_inbox: int
    status: str = "ok"
    message: str | None = None


def _rank_candidates(
    db: sqlite3.Connection, items: Sequence[replan.DailyItem], committed: Sequence[sqlite3.Row]
) -> list[RankCandidate]:
    seen: set[int] = set()
    out: list[RankCandidate] = []
    for it in items:
        if it.task_id is None or it.task_id in seen:
            continue
        seen.add(it.task_id)
        row = repo.get_task(db, it.task_id)
        if row is None:
            continue
        out.append(
            RankCandidate(
                id=row["id"],
                title=row["title"],
                est=row["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
                blocks=sum(1 for b in committed if b["task_id"] == row["id"]),
                priority=_PRIORITY.get(row["priority"], "normal"),
                due_label=row["due_date"],
                due_date=date.fromisoformat(row["due_date"]) if row["due_date"] else None,
                created=row["created_utc"],
            )
        )
    return out


def today_view(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
    llm: LLM | None = None,
    max_items: int = 5,
) -> TodayView:
    """Committed blocks, carried and due items (at most `max_items`), load against the cap, and the top 3."""
    settings = settings or context.get_settings(db)
    ctx = replan.context_from_conn(db, now, tz, settings)
    daily = replan.daily_plan(db, ctx, max_items)
    unread = int(db.execute("SELECT count(*) FROM notifications WHERE read_utc IS NULL").fetchone()[0])
    candidates = _rank_candidates(db, daily.items, repo.list_time_blocks(db, status="committed"))
    top, reason, fallback = fallback_ids(candidates), "", True
    view = TodayView(daily, top, reason, fallback, unread)
    if llm is not None and len(candidates) >= 2:
        goals = [r["statement"] for r in repo.list_goals(db, status="active")]
        ranked = llm_tasks.rank_today(candidates, llm=llm, today=utc_to_local(now, tz).date(), goals=goals)
        if ranked.status == "crisis":
            view.top, view.status, view.message = [], "crisis", ranked.message
        elif ranked.top and not ranked.used_fallback:
            view.top, view.top_reason, view.used_fallback = ranked.top, ranked.reason, False
    return view


@dataclass(slots=True)
class DayView:
    date: date
    weekday: str
    blocks: list[dict[str, Any]]
    planned_min: int
    cap_min: int
    over_cap: bool
    reminders_due: int


def week_view(
    db: sqlite3.Connection, *, now: datetime, tz: str, days: int = 7, settings: Settings | None = None
) -> list[DayView]:
    """Seven days of blocks with planned minutes against the daily cap (computed by code)."""
    settings = settings or context.get_settings(db)
    overrides = capacity.load_overrides(db)
    first = utc_to_local(now, tz).date()
    rows = [r for r in repo.list_time_blocks(db) if r["status"] in ("committed", "done", "slipped")]
    out: list[DayView] = []
    for i in range(days):
        day = first + timedelta(days=i)
        blocks = [
            {
                "id": r["id"],
                "task_id": r["task_id"],
                "title": r["title"],
                "start_local": r["start_local"],
                "end_local": r["end_local"],
                "kind": r["kind"],
                "status": r["status"],
                "pinned": bool(r["pinned"]),
            }
            for r in rows
            if utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), tz).date() == day
        ]
        planned = sum(
            (r["end_utc"] - r["start_utc"]) // 60
            for r in rows
            if r["kind"] == "task"
            and r["status"] in ("committed", "done")
            and utc_to_local(datetime.fromtimestamp(r["start_utc"], UTC), tz).date() == day
        )
        cap = math.floor(capacity.daily_capacity(day, settings.load_cap_min, overrides) + 1e-9)
        due = int(
            db.execute(
                "SELECT count(*) FROM reminder_instances WHERE substr(due_local,1,10)=? AND status<>'cancelled'",
                (day.isoformat(),),
            ).fetchone()[0]
        )
        out.append(DayView(day, day.strftime("%A"), blocks, planned, cap, planned > cap, due))
    return out


def sweep(db: sqlite3.Connection, *, now: datetime, tz: str) -> list[replan.SlippedBlock]:
    """End-of-day sweep: past, not-done task blocks become `slipped` (status only; times never change)."""
    with write_tx(db):
        return replan.sweep_slipped(db, now, tz)


# --------------------------------------------------------------------------- morning menu


@dataclass(slots=True)
class MenuResult:
    items: list[replan.SlippedItem]
    source: str
    """'llm' when the model's gated choices were used, otherwise 'fallback' (carry / shrink / defer)."""
    status: str = "ok"
    message: str | None = None
    proposal_ids: list[int] = field(default_factory=list)
    batch_id: str | None = None
    flag_notice: str | None = None


def morning_menu(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    llm: LLM | None = None,
    settings: Settings | None = None,
    sweep_first: bool = True,
) -> MenuResult:
    """Slipped items with checked options. The model picks from a closed menu; code gates `drop`."""
    settings = settings or context.get_settings(db)
    if sweep_first:
        sweep(db, now=now, tz=tz)
    ctx = replan.context_from_conn(db, now, tz, settings)
    items = replan.slipped_menu(db, ctx)
    if not items or llm is None:
        return MenuResult(items, "fallback")
    inputs: list[ReplanInput] = []
    for i in items:
        row = repo.get_task(db, i.task_id)
        if row is None:  # pragma: no cover - slipped_menu only lists existing tasks
            continue
        inputs.append(
            ReplanInput(
                task_id=i.task_id,
                title=i.title,
                slips=i.slips,
                est=row["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN,
                min_text=row["mvv"],
                unwanted=i.unwanted,
            )
        )
    remaining = replan.daily_plan(db, ctx).remaining_min
    res = llm_tasks.replan_options(inputs, llm=llm, today=utc_to_local(now, tz).date(), capacity_left=remaining)
    if res.status == "crisis":
        return MenuResult(items, "fallback", "crisis", res.message)
    if res.status != "ok" or not res.drafts:
        return MenuResult(items, "fallback", "ok", None if res.status == "ok" else INVALID_MESSAGE)
    drafts = {int(d.payload["task_id"]): d for d in res.drafts}
    items = replan.slipped_menu(db, ctx, llm_choices={tid: d.kind for tid, d in drafts.items()})
    batch = proposals.new_batch_id()
    ids: list[int] = []
    for item in items:
        draft = drafts.get(item.task_id)
        if item.suggested is None or draft is None:
            continue
        try:
            made = tasks_ops.propose_option(
                db,
                item.task_id,
                item.suggested,
                now=now,
                tz=tz,
                mvv=draft.payload.get("mvv"),
                when=draft.payload.get("when"),
                next_actions=draft.payload.get("next_actions"),
                why=draft.payload.get("why"),
                origin="replan",
                batch_id=batch,
            )
        except ValueError:
            continue  # an unusable model choice leaves the fallback menu for that item
        ids.append(made.proposal_id)
    return MenuResult(items, "llm", "ok", None, ids, batch if ids else None, res.flag_notice)


# --------------------------------------------------------------------------- interruption


def propose_interruption(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    until: datetime | None = None,
    settings: Settings | None = None,
) -> ScheduleResult:
    """Unavailable from now until `until` (default: midnight): propose new slots for the affected blocks.

    Each `time_block` proposal names the block it replaces; nothing is changed until the user accepts.
    """
    settings = settings or context.get_settings(db)
    now_s = int(now.timestamp())
    if until is None:
        tomorrow = utc_to_local(now, tz).date() + timedelta(days=1)
        until = local_to_utc(datetime.combine(tomorrow, time(0, 0)), tz).utc
    until_s = int(until.timestamp())
    committed = repo.list_time_blocks(db, status="committed")
    affected = [
        r
        for r in committed
        if r["kind"] == "task"
        and r["task_id"] is not None
        and r["end_utc"] > now_s
        and r["start_utc"] < until_s
        and (t := repo.get_task(db, r["task_id"])) is not None
        and t["status"] == "active"
    ]
    batch = proposals.new_batch_id()
    out = ScheduleResult(batch)
    if not affected:
        return out
    by_task: dict[int, list[sqlite3.Row]] = {}
    for r in affected:
        by_task.setdefault(r["task_id"], []).append(r)
    affected_ids = {r["id"] for r in affected}
    ctx = replan.context_from_conn(db, now, tz, settings)
    task_rows: dict[int, sqlite3.Row] = {}
    for tid in by_task:
        found = repo.get_task(db, tid)
        if found is not None:
            task_rows[tid] = found
    plan_tasks = [
        PlanTask(
            id=tid,
            title=t["title"],
            estimate_min=max(
                5, math.floor(sum((b["end_utc"] - b["start_utc"]) // 60 for b in blocks) / ctx.buffer + 1e-9)
            ),
            energy=t["energy"],
            priority=t["priority"],
            created_utc=t["created_utc"],
        )
        for tid, blocks in by_task.items()
        if (t := task_rows.get(tid)) is not None
    ]
    fixed = fixed_blocks_from_rows([r for r in committed if r["id"] not in affected_ids])
    fixed.append(FixedBlock(now, until, "Interruption"))
    result = place(
        plan_tasks,
        fixed,
        ctx.availability,
        ctx.cap,
        ctx.buffer,
        ctx.horizon_days,
        now=now,
        tz=tz,
        overrides=ctx.overrides,
        committed_load=tasks_ops.committed_load(committed, tz, affected_ids),
        quiet=ctx.quiet,
    )
    out.unplaced = [
        UnplacedView(u.task_id, str(task_rows[u.task_id]["title"]), u.reason)
        for u in result.unplaced
        if task_rows.get(u.task_id)
    ]
    out.conflicts = proposals.conflicts_to_json(result.conflicts)
    with write_tx(db):
        for tid, blocks in by_task.items():
            adds = sorted((b for b in result.adds if b.task_id == tid), key=lambda b: b.start_utc)
            old = sorted(blocks, key=lambda r: r["start_utc"])
            task = task_rows.get(tid)
            if task is None:
                continue
            for i, add in enumerate(adds):
                replaced = [r["id"] for r in (old[i:] if i == len(adds) - 1 else old[i : i + 1])]
                payload = _block_payload(
                    task,
                    add.start_utc,
                    add.end_utc,
                    add.tz,
                    replaces_block_ids=replaced,
                    replaces_pinned=any(r["pinned"] for r in old if r["id"] in replaced),
                )
                out.proposal_ids.append(
                    proposals.create_proposal(
                        db, now_s, batch_id=batch, origin="replan", kind="time_block", payload=payload, target_id=tid
                    )
                )
    return out


# --------------------------------------------------------------------------- decompose


@dataclass(slots=True)
class DecomposeOutcome:
    status: str
    needs_more: list[str] = field(default_factory=list)
    batch_id: str | None = None
    proposal_ids: list[int] = field(default_factory=list)
    message: str | None = None
    flag_notice: str | None = None


def decompose_goal(
    db: sqlite3.Connection,
    goal_id: int,
    *,
    now: datetime,
    tz: str,
    llm: LLM,
    woop: dict[str, str] | None = None,
    settings: Settings | None = None,
    reasoning: str = "none",
    region: str = "US",
) -> DecomposeOutcome:
    """Goal -> projects and next actions as SUGGESTED proposals (origin decompose). Never auto-accepted."""
    goal = repo.get_goal(db, goal_id)
    if goal is None:
        raise LookupError(f"no goal {goal_id}")
    settings = settings or context.get_settings(db)
    ctx = replan.context_from_conn(db, now, tz, settings)
    committed = repo.list_time_blocks(db, status="committed")
    load = tasks_ops.committed_load(committed, tz)
    today = utc_to_local(now, tz).date()
    week = [today + timedelta(days=i) for i in range(7)]
    free = sum(capacity.daily_capacity(d, ctx.cap, ctx.overrides) - load.get(d, 0) for d in week)
    remaining = max(60, int(free))
    low = any(capacity.override_factor(d, ctx.overrides) < 1.0 for d in week)
    saved: dict[str, str] = json.loads(goal["woop_json"]) if goal["woop_json"] else {}
    answers = {**saved, **(woop or {})}
    res = llm_tasks.decompose_goal(
        goal["statement"],
        llm=llm,
        today=today,
        capacity_minutes=remaining,
        why=goal["why"],
        target_date=goal["target_date"],
        wish=answers.get("wish"),
        outcome=answers.get("outcome"),
        obstacle=answers.get("obstacle"),
        plan=answers.get("plan"),
        context_sections=[f"{s.section}: {s.body}" for s in context.get_sections(db)],
        low_capacity=low,
        reasoning=reasoning,
        region=region,
    )
    if res.status == "crisis":
        return DecomposeOutcome("crisis", message=res.message)
    if res.status != "ok":
        return DecomposeOutcome(res.status, message=res.message or INVALID_MESSAGE)
    if res.needs_more or not res.drafts:
        return DecomposeOutcome("ok", needs_more=list(res.needs_more), flag_notice=res.flag_notice)
    now_s = int(now.timestamp())
    batch = proposals.new_batch_id()
    ids: list[int] = []
    project_ids: dict[int, int] = {}
    with write_tx(db):
        project_index = 0
        for d in res.drafts:
            if d.kind != "project":
                continue
            payload = {**d.payload, "goal_id": goal_id, "suggested": True, "questions": []}
            pid = proposals.create_proposal(
                db, now_s, batch_id=batch, origin="decompose", kind="project", payload=payload, target_id=goal_id
            )
            project_ids[project_index] = pid
            project_index += 1
            ids.append(pid)
        for d in res.drafts:
            if d.kind != "task":
                continue
            p = dict(d.payload)
            payload = {
                "title": p["title"],
                "next_action": p["next_action"],
                "estimate_min": p["estimate_minutes"],
                "priority": 2,
                "suggested": True,
                "questions": [],
                "goal_id": goal_id,
                "project_proposal_id": project_ids.get(int(p.get("project_index", 0))),
            }
            for key in ("energy", "mvv", "if_then"):
                if p.get(key):
                    payload[key] = p[key]
            ids.append(
                proposals.create_proposal(db, now_s, batch_id=batch, origin="decompose", kind="task", payload=payload)
            )
    return DecomposeOutcome("ok", batch_id=batch, proposal_ids=ids, flag_notice=res.flag_notice)
