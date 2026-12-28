"""Bottlenecks for the person: code finds them, an explicit click phrases them, another click makes a proposal.

- `detect` and `today_cards` read the tables and write nothing. Opening a page never calls the model.
- `explain` is the only model call (T10 `bottleneck_explain`). It writes nothing but the call log. A model text is kept
  only when it passes `validate.bottleneck_text_problem` (every number is in the evidence, neutral copy, no title echo);
  otherwise the rule's fixed template is shown.
- `propose` ("Create proposal") turns one bottleneck into an ordinary proposal through the existing services: shrink,
  split, defer, a lighter week (capacity_change), an ask-for-next-step task, or a gated drop. It never applies anything.
  A second click on the same action returns the proposal that is already waiting.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM
from momentum.llm import tasks as llm_tasks
from momentum.llm import validate
from momentum.llm.copy_rules import TEMPLATES
from momentum.llm.injection import sanitise_label
from momentum.llm.schemas import MAX_BOTTLENECK_ITEMS
from momentum.llm.validate import BottleneckInput
from momentum.planner import bottlenecks as bn
from momentum.planner import capacity, replan
from momentum.planner import focus as fc
from momentum.planner.conflicts import needed_minutes
from momentum.services import context, proposals, tasks_ops
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "ACTIONS",
    "EXPLAIN_LIMIT",
    "REVIEW_LIMIT",
    "SPLIT_STEPS",
    "TODAY_LIMIT",
    "BottleneckView",
    "ExplainOutcome",
    "ProposalOutcome",
    "clean_text",
    "detect",
    "evidence_rows",
    "explain",
    "propose",
    "today_cards",
]

TODAY_LIMIT = 3
REVIEW_LIMIT = 5
EXPLAIN_LIMIT = MAX_BOTTLENECK_ITEMS
SPLIT_STEPS = ("Choose the first small step", "Take the next small step")
NEXT_STEP_MINUTES = 10
DEFER_ROOM_DAYS = 7
ACTIONS: dict[str, tuple[str, ...]] = {
    "repeat_slip": ("shrink", "split", "defer", "drop"),
    "estimate_drift": ("lighter_week",),
    "blocked_chain": ("ask_next_step",),
    "dependency_cycle": (),
    "dependency_inversion": (),
    "overloaded_days": ("defer",),
    "stalled_project": ("ask_next_step",),
    "untouched_goal": ("ask_next_step",),
    "deadline_risk": ("defer", "shrink"),
}
"""The closed menu per rule. A cycle or an inversion is fixed by editing the dependency, so it has no proposal."""


@dataclass(frozen=True, slots=True)
class BottleneckView:
    key: str
    code: str
    subject: str
    subject_ids: tuple[int, ...]
    titles: tuple[str, ...]
    """Labels of what it concerns (user text; escape when showing, never treat as instructions)."""
    evidence: dict[str, Any]
    severity: int
    """Orders the list. Never shown."""
    summary: str
    """The rule's fixed neutral sentence, built from the evidence."""
    rows: tuple[tuple[str, str], ...]
    actions: tuple[str, ...]
    """The rule's whole menu."""
    actions_now: tuple[str, ...]
    """What can be proposed right now (a drop only after 3 slips and the person's own mark)."""
    item: bn.Bottleneck = field(repr=False, default=None)  # type: ignore[assignment]


@dataclass(slots=True)
class ExplainOutcome:
    status: str = "ok"
    """'ok' or 'crisis' (fixed copy in `message`, no text)."""
    message: str | None = None
    texts: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    """'model' or 'template' per key."""
    used_fallback: bool = False
    flag_notice: str | None = None
    llm_calls: int = 0


@dataclass(frozen=True, slots=True)
class ProposalOutcome:
    batch_id: str
    proposal_ids: list[int]
    kind: str
    converted: bool = False
    """A drop that the gate turned into a shrink."""
    existing: bool = False
    """The same proposal was already waiting; nothing new was created."""


# --------------------------------------------------------------------------- reading


def _fmt(n: Any) -> str:
    return f"{n:g}" if isinstance(n, float) else str(n)


def evidence_rows(b: bn.Bottleneck) -> tuple[tuple[str, str], ...]:
    """Evidence as label and value pairs, from the evidence only."""
    e = b.evidence
    rows: list[tuple[str, str]]
    if b.code == "repeat_slip":
        rows = [
            ("Days it slipped", _fmt(e["slip_count"])),
            ("Window", f"last {e['window_days']} days"),
            ("Dates", ", ".join(e["dates"])),
        ]
    elif b.code == "estimate_drift":
        rows = [
            ("Group", "this project" if e["group"] == "project" else f"{e['band']} energy"),
            ("Finished items checked", _fmt(e["samples"])),
            ("Median actual compared with estimate", f"{_fmt(e['median_ratio'])} times"),
            ("Estimated in total", f"{e['estimate_total']} min"),
            ("Took in total", f"{e['actual_total']} min"),
        ]
    elif b.code == "blocked_chain":
        rows = [
            ("Items waiting on it", _fmt(e["dependents"])),
            ("Days without a change", _fmt(e["idle_days"])),
            ("Marked as waiting on someone", "yes" if e["waiting_on"] else "no"),
        ]
    elif b.code == "dependency_cycle":
        rows = [("Items in the group", _fmt(e["size"]))]
    elif b.code == "dependency_inversion":
        rows = [
            ("This item is due", e["task_due"]),
            ("What it depends on is due", e["prereq_due"]),
            ("Days between", _fmt(e["days_between"])),
        ]
    elif b.code == "overloaded_days":
        rows = [("Window", f"next {e['window_days']} days"), ("Days over the daily cap", _fmt(e["over_cap_day_count"]))]
        rows.extend((d["date"], f"{d['planned_min']} min planned, cap {d['cap_min']} min") for d in e["days"])
        rows.extend([("Time needed", f"{e['demand_min']} min"), ("Room", f"{e['capacity_min']} min")])
    elif b.code == "stalled_project":
        rows = [
            ("Project age", f"{e['age_days']} days"),
            ("Items done", _fmt(e["done_count"])),
            ("Items set aside for someday", _fmt(e["someday_count"])),
        ]
    elif b.code == "untouched_goal":
        rows = [
            ("Days without activity", _fmt(e["days_untouched"])),
            ("Last activity", e["last_activity"]),
            ("Open items", _fmt(e["active_task_count"])),
        ]
    else:  # deadline_risk
        date_key = "target_date" if e["scope"] == "goal" else "due_date"
        rows = [
            ("Date", e[date_key]),
            ("Days available", _fmt(e["days"])),
            ("Work needed, with buffer", f"{e['demand_min']} min"),
            ("Room", f"{e['capacity_min']} min"),
            ("Items counted", _fmt(e["task_count"])),
        ]
    return tuple(rows)


def _titles(b: bn.Bottleneck, snap: bn.Snapshot) -> tuple[str, ...]:
    if b.subject in ("task", "tasks"):
        by_id = {t.id: t.title for t in snap.tasks}
        return tuple(by_id[i] for i in b.subject_ids if i in by_id)
    if b.subject == "project":
        by_project = {p.id: p.title for p in snap.projects}
        return tuple(by_project[i] for i in b.subject_ids if i in by_project)
    if b.subject == "goal":
        by_goal = {g.id: g.title for g in snap.goals}
        return tuple(by_goal[i] for i in b.subject_ids if i in by_goal)
    return ()


def _actions_now(db: sqlite3.Connection, b: bn.Bottleneck) -> tuple[str, ...]:
    menu = ACTIONS[b.code]
    if b.code == "repeat_slip":
        task_id = b.subject_ids[0]
        allowed = replan.drop_allowed(replan.slip_count(db, task_id), replan.is_unwanted(db, task_id))
        return tuple(a for a in menu if a != "drop" or allowed)
    if b.code == "deadline_risk" and b.evidence["scope"] == "goal":
        return ("shrink",)
    return menu


def _view(db: sqlite3.Connection, b: bn.Bottleneck, snap: bn.Snapshot) -> BottleneckView:
    return BottleneckView(
        key=b.key,
        code=b.code,
        subject=b.subject,
        subject_ids=b.subject_ids,
        titles=_titles(b, snap),
        evidence=dict(b.evidence),
        severity=b.severity,
        summary=bn.template_text(b),
        rows=evidence_rows(b),
        actions=ACTIONS[b.code],
        actions_now=_actions_now(db, b),
        item=b,
    )


def _detect_full(
    db: sqlite3.Connection, now: datetime, tz: str, settings: Settings | None
) -> tuple[list[BottleneckView], bn.Snapshot]:
    snap = bn.load_snapshot(db, now, tz, settings or context.get_settings(db))
    return [_view(db, b, snap) for b in bn.detect_all(snap)], snap


def detect(
    db: sqlite3.Connection, *, now: datetime, tz: str, settings: Settings | None = None, limit: int | None = None
) -> list[BottleneckView]:
    """The ranked bottlenecks right now. Reads only. Opening a page calls this and nothing else."""
    views, _ = _detect_full(db, now, tz, settings)
    return views if limit is None else views[:limit]


def today_cards(
    db: sqlite3.Connection, *, now: datetime, tz: str, settings: Settings | None = None
) -> list[BottleneckView]:
    """The card on Today: at most three, the same ranking as the Review page."""
    return detect(db, now=now, tz=tz, settings=settings, limit=TODAY_LIMIT)


# --------------------------------------------------------------------------- explain (one explicit click)


def _input_for(view: BottleneckView, ref: str) -> BottleneckInput:
    return BottleneckInput(ref, view.code, view.evidence, view.titles)


def clean_text(view: BottleneckView, text: str) -> str | None:
    """The text, tidied, when it passes every check for this bottleneck; otherwise None."""
    tidy = " ".join(text.split())
    return None if validate.bottleneck_text_problem(tidy, _input_for(view, "b0")) else tidy


def explain(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    llm: LLM,
    settings: Settings | None = None,
    limit: int = EXPLAIN_LIMIT,
) -> ExplainOutcome:
    """Ask the model to phrase the top bottlenecks. Call only from a click. Writes nothing but the call log."""
    views = detect(db, now=now, tz=tz, settings=settings, limit=min(limit, EXPLAIN_LIMIT))
    out = ExplainOutcome()
    if not views:
        return out
    inputs = [_input_for(v, f"b{n}") for n, v in enumerate(views, start=1)]
    res = llm_tasks.explain_bottlenecks(inputs, llm=llm, today=utc_to_local(now, tz).date())
    out.llm_calls, out.flag_notice = res.llm_calls, res.flag_notice
    if res.status == "crisis":
        out.status, out.message = "crisis", res.message
        return out
    out.used_fallback = res.status != "ok"
    for inp, view in zip(inputs, views, strict=True):
        model_text = res.texts.get(inp.ref)
        cleaned = clean_text(view, model_text) if model_text else None
        out.texts[view.key] = cleaned or view.summary
        out.sources[view.key] = "model" if cleaned else "template"
    return out


# --------------------------------------------------------------------------- Create proposal


def _task_rows(db: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    return {r["id"]: r for r in repo.list_rows(db, "tasks")}


def _estimate(row: sqlite3.Row) -> int:
    return int(row["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN)


def _largest(db: sqlite3.Connection, ids: Sequence[int]) -> int:
    rows = _task_rows(db)
    live = [i for i in ids if i in rows and rows[i]["status"] == "active"]
    if not live:
        raise ValueError("There is nothing open to change here.")
    return max(live, key=lambda i: (_estimate(rows[i]), -i))


def _goal_task_ids(db: sqlite3.Connection, goal_id: int) -> list[int]:
    projects = {p["id"] for p in repo.list_projects(db, goal_id=goal_id) if p["status"] != "dropped"}
    return [
        r["id"]
        for r in repo.list_rows(db, "tasks")
        if r["project_id"] in projects and r["status"] == "active" and r["recurrence_id"] is None
    ]


def _lowest_focus(
    db: sqlite3.Connection, now: datetime, tz: str, settings: Settings, snap: bn.Snapshot, view: BottleneckView
) -> int:
    """The item to defer when days are over the cap: the lowest focus score among tasks that hold time on an
    over-cap day (or, when only the week's demand is over, among tasks due this week). Today's pinned blocks go last."""
    over = {date.fromisoformat(d["date"]) for d in view.evidence["days"]}
    rows = _task_rows(db)
    candidates: set[int] = set()
    for b in repo.list_time_blocks(db, status="committed", kind="task"):
        day = utc_to_local(datetime.fromtimestamp(b["start_utc"], UTC), tz).date()
        if day in over and b["task_id"] in rows and rows[b["task_id"]]["status"] == "active":
            candidates.add(int(b["task_id"]))
    if not candidates:
        last = snap.today + timedelta(days=bn.OVERLOAD_WINDOW_DAYS - 1)
        candidates = {
            t.id
            for t in snap.tasks
            if t.status == "active" and not t.recurring and t.due_date is not None and t.due_date <= last
        }
    if not candidates:
        raise ValueError("There is nothing to move: no item holds time on those days.")
    focus = fc.load(db, now, tz, settings)
    score = {i.task_id: i.score for i in focus.ranked}
    score.update({i.task_id: 10**6 for i in focus.pinned})

    def order(i: int) -> tuple[int, int, int]:
        due = date.fromisoformat(rows[i]["due_date"]) if rows[i]["due_date"] else date.max
        return (score.get(i, 0), -due.toordinal(), -i)  # lowest score first, then the latest date, then the newest id

    return min(candidates, key=order)


def _room_days(snap: bn.Snapshot, need: int) -> int:
    for k in range(1, DEFER_ROOM_DAYS + 1):
        day = snap.today + timedelta(days=k)
        cap = capacity.daily_capacity(day, snap.cap, snap.overrides)
        planned = snap.planned_min.get(day, 0)
        if planned <= cap and planned + need <= cap:
            return k
    return DEFER_ROOM_DAYS


def _open_same(db: sqlite3.Connection, kind: str, *, target_id: int | None = None, key: str | None = None) -> Any:
    for p in proposals.list_proposals(db, status="proposed", kind=kind):
        if key is not None and p.payload.get("bottleneck") == key:
            return p
        if key is None and p.target_id == target_id and p.origin == "review":
            return p
    return None


def _existing(p: Any, kind: str, converted: bool = False) -> ProposalOutcome:
    return ProposalOutcome(p.batch_id, [p.id], kind, converted=converted, existing=True)


def _next_step_payload(db: sqlite3.Connection, view: BottleneckView) -> dict[str, Any]:
    label = sanitise_label(view.titles[0] if view.titles else "", max_len=150)
    project_id: int | None = None
    if view.code == "stalled_project":
        title, project_id = f"Next step for {label}", view.subject_ids[0]
    elif view.code == "blocked_chain":
        row = repo.get_task(db, view.subject_ids[0])
        title = f"Follow up on {label}"
        project_id = None if row is None else row["project_id"]
    else:  # untouched_goal
        title = f"One small step for {label}"
        live = [p for p in repo.list_projects(db, goal_id=view.subject_ids[0]) if p["status"] == "active"]
        project_id = live[0]["id"] if live else None
    return {
        "title": title[:200],
        "next_action": title[:200],
        "estimate_min": NEXT_STEP_MINUTES,
        "priority": 2,
        "project_id": project_id,
        "questions": [],
        "why": view.summary,
        "bottleneck": view.key,
    }


def _lighter_week(view: BottleneckView, today: date) -> dict[str, Any]:
    ratio = float(view.evidence["median_ratio"])
    factor = min(max(math.floor(10 / ratio + 1e-9) / 10, 0.2), 1.0)
    monday = today + timedelta(days=7 - today.weekday())
    year, week, _ = monday.isocalendar()
    return {
        "cap_factor": factor,
        "start_date": monday.isoformat(),
        "end_date": (monday + timedelta(days=6)).isoformat(),
        "reason": "Suggested after a check of how long finished items took",
        "iso_week": f"{year}-W{week:02d}",
        "why": view.summary,
        "scope": "next_week",
        "questions": [],
        "bottleneck": view.key,
    }


def propose(
    db: sqlite3.Connection,
    key: str,
    action: str,
    *,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
) -> ProposalOutcome:
    """Create the proposal for one bottleneck and one action from its closed menu. Applies nothing.

    Raises LookupError when the key is not a bottleneck right now, ValueError when the action is not on its menu.
    """
    held = settings or context.get_settings(db)
    views, snap = _detect_full(db, now, tz, held)
    view = next((v for v in views if v.key == key), None)
    if view is None:
        raise LookupError("That item is no longer flagged.")
    if action not in view.actions_now and not (action == "drop" and "drop" in view.actions):
        raise ValueError("That action is not available for this item.")
    now_s = int(now.timestamp())
    today = snap.today
    if action == "ask_next_step":
        found = _open_same(db, "task", key=view.key)
        if found is not None:
            return _existing(found, "task")
        with write_tx(db):
            pid = proposals.create_proposal(
                db,
                now_s,
                batch_id=proposals.new_batch_id(),
                origin="review",
                kind="task",
                payload=_next_step_payload(db, view),
            )
        row = proposals.get_proposal(db, pid)
        assert row is not None  # noqa: S101 - just created
        return ProposalOutcome(row.batch_id, [pid], "task")
    if action == "lighter_week":
        found = _open_same(db, "capacity_change", key=view.key)
        if found is not None:
            return _existing(found, "capacity_change")
        with write_tx(db):
            pid = proposals.create_proposal(
                db,
                now_s,
                batch_id=proposals.new_batch_id(),
                origin="review",
                kind="capacity_change",
                payload=_lighter_week(view, today),
            )
        row = proposals.get_proposal(db, pid)
        assert row is not None  # noqa: S101 - just created
        return ProposalOutcome(row.batch_id, [pid], "capacity_change")

    # shrink, split, defer or drop: all on one task, through the existing option service
    when: dict[str, Any] | None = None
    if view.code == "repeat_slip":
        target = view.subject_ids[0]
        when = {"type": "relative_day", "days": 1, "part_of_day": "morning"}
    elif view.code == "overloaded_days":
        target = _lowest_focus(db, now, tz, held, snap, view)
        target_row = repo.get_task(db, target)
        need = needed_minutes(_estimate(target_row), snap.buffer) if target_row is not None else 0
        when = {"type": "relative_day", "days": _room_days(snap, need), "part_of_day": "morning"}
        has_block = any(
            b["task_id"] == target and b["end_utc"] > now_s
            for b in repo.list_time_blocks(db, status="committed", kind="task")
        )
        if has_block and repo.list_availability(db):
            moved = tasks_ops.propose_reschedule(db, target, now=now, tz=tz)
            if moved.proposal_ids:
                return ProposalOutcome(moved.batch_id, moved.proposal_ids, "time_block")
    else:  # deadline_risk
        ids = _goal_task_ids(db, view.subject_ids[0]) if view.subject == "goal" else list(view.subject_ids)
        target = _largest(db, ids)
        if action == "defer":
            cap_day = max(held.load_cap_min, 1)
            extra = max(1, math.ceil(int(view.evidence["shortfall_min"]) / cap_day))
            new_day = date.fromisoformat(str(view.evidence["due_date"])) + timedelta(days=extra)
            when = {"type": "date", "date": new_day.isoformat()}
    slips, unwanted = replan.slip_count(db, target), replan.is_unwanted(db, target)
    kind, converted = replan.gate_option(action, slips=slips, unwanted=unwanted)
    found = _open_same(db, kind, target_id=target)
    if found is not None:
        return _existing(found, kind, converted)
    made = tasks_ops.propose_option(
        db,
        target,
        action,
        now=now,
        tz=tz,
        mvv=TEMPLATES["mvv"] if kind == "shrink" else None,
        when=when if kind == "defer" else None,
        next_actions=list(SPLIT_STEPS) if kind == "split" else None,
        why=view.summary,
        origin="review",
    )
    row = proposals.get_proposal(db, made.proposal_id)
    assert row is not None  # noqa: S101 - just created
    return ProposalOutcome(row.batch_id, [made.proposal_id], made.kind, converted=made.converted)
