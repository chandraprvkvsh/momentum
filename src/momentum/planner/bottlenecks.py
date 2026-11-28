"""The bottleneck detector (ADDENDUM-3 D5, phase P11).

Eight rules, each a pure function over a `Snapshot` (plain facts read from the tables). Code decides what counts as a
bottleneck and attaches the evidence (counts, dates, ids). Nothing here calls a model, writes a row or ranks by a
score the person sees: `Bottleneck.severity` only orders the list and is never shown.

Rules (the thresholds are the named constants below):

- `repeat_slip`: an open task had planned time pass on at least 3 different days in the last 14 days.
- `estimate_drift`: the median actual/estimate of the last 10 completions in one project or energy band is >= 1.5.
- `blocked_chain`: an open task with no unmet prerequisite holds up at least 2 open tasks (through the chain), or is
  marked "waiting on" someone, and it has not been touched for at least 7 days.
- `dependency_cycle` / `dependency_inversion`: open tasks wait on each other, or a task is due before something it
  depends on.
- `overloaded_days`: at least 3 of the next 7 days hold more committed time than the cap, or the week's demand
  (committed time plus unscheduled tasks due that week, with buffer) exceeds its capacity.
- `stalled_project`: an active project, at least 3 days old, has no open task.
- `untouched_goal`: an active goal has seen no activity on any of its tasks for at least 21 days.
- `deadline_risk`: a goal's open work (with buffer) exceeds the capacity up to its target date, or the work due by a
  task date exceeds the capacity up to that date (the first such date is reported).

Every threshold is a named constant below; they are design choices (UNVERIFIED as evidence), tested at their edges.
Reading never writes: `detect` takes a connection and only runs SELECTs.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.interfaces import PlanTask
from momentum.planner import capacity, conflicts, replan
from momentum.planner.capacity import CapacityOverride
from momentum.planner.conflicts import needed_minutes
from momentum.planner.focus import task_touch_times
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "BLOCKED_IDLE_DAYS",
    "BLOCKED_MIN_DEPENDENTS",
    "CODES",
    "DEADLINE_HORIZON_DAYS",
    "ESTIMATE_DRIFT_RATIO",
    "ESTIMATE_DRIFT_SAMPLES",
    "OVERLOAD_DAYS_MIN",
    "OVERLOAD_WINDOW_DAYS",
    "REPEAT_SLIP_MIN",
    "REPEAT_SLIP_WINDOW_DAYS",
    "SEVERITY_BASE",
    "STALLED_MIN_AGE_DAYS",
    "UNTOUCHED_GOAL_DAYS",
    "Bottleneck",
    "GoalFact",
    "ProjectFact",
    "Snapshot",
    "TaskFact",
    "detect",
    "detect_all",
    "detect_blocked_chain",
    "detect_deadline_risk",
    "detect_dependency_problems",
    "detect_estimate_drift",
    "detect_overloaded_days",
    "detect_repeat_slip",
    "detect_stalled_projects",
    "detect_untouched_goals",
    "load_snapshot",
    "template_text",
]

# --------------------------------------------------------------------------- thresholds (one place)

REPEAT_SLIP_MIN = 3
"""Distinct local days on which planned time for one task passed without it being done."""
REPEAT_SLIP_WINDOW_DAYS = 14
"""The window ends today and starts 13 days earlier (14 calendar days in all)."""
ESTIMATE_DRIFT_RATIO = 1.5
ESTIMATE_DRIFT_SAMPLES = 10
"""The median is taken over exactly the last 10 completions of the group; fewer completions never fire."""
BLOCKED_MIN_DEPENDENTS = 2
BLOCKED_IDLE_DAYS = 7
OVERLOAD_DAYS_MIN = 3
OVERLOAD_WINDOW_DAYS = 7
STALLED_MIN_AGE_DAYS = 3
"""A project younger than this is not stalled yet (its first steps may still be in the inbox)."""
UNTOUCHED_GOAL_DAYS = 21
DEADLINE_HORIZON_DAYS = 30
"""Task deadlines further away than this are not looked at."""
DEFAULT_ESTIMATE_MIN = replan.DEFAULT_ESTIMATE_MIN
WAITING_PHRASE = re.compile(r"\bwaiting\s+on\b", re.IGNORECASE)

CODES = (
    "dependency_cycle",
    "deadline_risk",
    "overloaded_days",
    "blocked_chain",
    "dependency_inversion",
    "repeat_slip",
    "stalled_project",
    "estimate_drift",
    "untouched_goal",
)
SEVERITY_BASE: Mapping[str, int] = {
    "dependency_cycle": 90,
    "deadline_risk": 80,
    "overloaded_days": 70,
    "blocked_chain": 60,
    "dependency_inversion": 50,
    "repeat_slip": 40,
    "stalled_project": 30,
    "estimate_drift": 20,
    "untouched_goal": 10,
}
"""Order only: structural errors first, then dates and load, then flow, then drift. Never shown to the person.
A rule's own size (0 to 9) is added, so it can order bottlenecks of one rule but never cross into the next rule."""


# --------------------------------------------------------------------------- plain facts


@dataclass(frozen=True, slots=True)
class TaskFact:
    id: int
    title: str = ""
    project_id: int | None = None
    status: str = "active"
    estimate_min: int | None = None
    energy: str | None = None
    due_date: date | None = None
    created_utc: int = 0
    completed_utc: int | None = None
    actual_min: int | None = None
    recurring: bool = False
    waiting_phrase: bool = False


@dataclass(frozen=True, slots=True)
class ProjectFact:
    id: int
    goal_id: int | None
    title: str
    status: str
    created_utc: int


@dataclass(frozen=True, slots=True)
class GoalFact:
    id: int
    title: str
    status: str
    created_utc: int
    target_date: date | None = None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything the rules read, as plain values. `slip_days` holds distinct local ISO dates per task, `touched` the
    last time (UTC seconds) the person touched a task, `planned_min` committed task-block minutes per local day."""

    today: date
    tz: str = "UTC"
    tasks: tuple[TaskFact, ...] = ()
    projects: tuple[ProjectFact, ...] = ()
    goals: tuple[GoalFact, ...] = ()
    deps: tuple[tuple[int, int], ...] = ()
    """(task id, id of the task it depends on)."""
    slip_days: Mapping[int, tuple[str, ...]] = field(default_factory=dict)
    touched: Mapping[int, int] = field(default_factory=dict)
    planned_min: Mapping[date, int] = field(default_factory=dict)
    scheduled_ids: frozenset[int] = frozenset()
    """Tasks with a committed block inside the overload window (their time is already in `planned_min`)."""
    cap: int = 300
    overrides: tuple[CapacityOverride, ...] = ()
    buffer: float = 1.3


@dataclass(frozen=True, slots=True)
class Bottleneck:
    code: str
    subject: str
    """'task', 'tasks', 'project', 'goal', 'energy' or 'plan'."""
    subject_ids: tuple[int, ...]
    key: str
    """Stable text id, for example `repeat_slip:task:12`; the web layer looks a bottleneck up by it."""
    evidence: Mapping[str, Any]
    severity: int


def _make(
    code: str, subject: str, ids: tuple[int, ...], evidence: Mapping[str, Any], magnitude: int, tail: str = ""
) -> Bottleneck:
    suffix = tail or "-".join(str(i) for i in ids)
    key = ":".join(p for p in (code, subject, suffix) if p)
    return Bottleneck(code, subject, ids, key, evidence, SEVERITY_BASE[code] + max(0, min(magnitude, 9)))


def _day_of(seconds: int, tz: str) -> date:
    return utc_to_local(datetime.fromtimestamp(seconds, UTC), tz).date()


def _open_plain(snap: Snapshot) -> list[TaskFact]:
    return sorted((t for t in snap.tasks if t.status == "active" and not t.recurring), key=lambda t: t.id)


# --------------------------------------------------------------------------- 1. repeat_slip


def detect_repeat_slip(snap: Snapshot) -> list[Bottleneck]:
    first = (snap.today - timedelta(days=REPEAT_SLIP_WINDOW_DAYS - 1)).isoformat()
    last = snap.today.isoformat()
    found: list[Bottleneck] = []
    for task in _open_plain(snap):
        days = sorted({d for d in snap.slip_days.get(task.id, ()) if first <= d <= last})
        if len(days) >= REPEAT_SLIP_MIN:
            evidence = {
                "slip_count": len(days),
                "window_days": REPEAT_SLIP_WINDOW_DAYS,
                "dates": days,
                "task_ids": [task.id],
            }
            found.append(_make("repeat_slip", "task", (task.id,), evidence, len(days)))
    return found


# --------------------------------------------------------------------------- 2. estimate_drift


def detect_estimate_drift(snap: Snapshot) -> list[Bottleneck]:
    groups: dict[tuple[str, int | str], list[TaskFact]] = defaultdict(list)
    for t in snap.tasks:
        if (
            t.status == "done"
            and not t.recurring
            and (t.actual_min or 0) > 0
            and (t.estimate_min or 0) > 0
            and t.completed_utc is not None
        ):
            if t.project_id is not None:
                groups[("project", t.project_id)].append(t)
            if t.energy:
                groups[("energy", t.energy)].append(t)
    threshold = Fraction(str(ESTIMATE_DRIFT_RATIO))
    found: list[Bottleneck] = []
    for (kind, ref), members in sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        if len(members) < ESTIMATE_DRIFT_SAMPLES:
            continue
        recent = sorted(members, key=lambda t: (t.completed_utc or 0, t.id), reverse=True)[:ESTIMATE_DRIFT_SAMPLES]
        median = statistics.median(Fraction(t.actual_min or 0, t.estimate_min or 1) for t in recent)
        if median < threshold:
            continue
        evidence: dict[str, Any] = {"group": kind}
        evidence["project_id" if kind == "project" else "band"] = ref
        evidence.update(
            samples=len(recent),
            median_ratio=round(float(median), 2),
            estimate_total=sum(t.estimate_min or 0 for t in recent),
            actual_total=sum(t.actual_min or 0 for t in recent),
            task_ids=sorted(t.id for t in recent),
        )
        magnitude = int(float(median) * 2)
        if kind == "project":
            found.append(_make("estimate_drift", "project", (int(ref),), evidence, magnitude))
        else:
            found.append(_make("estimate_drift", "energy", (), evidence, magnitude, tail=str(ref)))
    return found


# --------------------------------------------------------------------------- 3. blocked_chain


def detect_blocked_chain(snap: Snapshot) -> list[Bottleneck]:
    by_id = {t.id: t for t in snap.tasks}
    active = {t.id for t in snap.tasks if t.status == "active"}
    unmet: dict[int, int] = defaultdict(int)
    dependents: dict[int, list[int]] = defaultdict(list)
    for task_id, dep_id in snap.deps:
        dep = by_id.get(dep_id)
        if dep is not None and dep.status in ("active", "someday"):
            unmet[task_id] += 1
        if task_id in active and dep_id in by_id:
            dependents[dep_id].append(task_id)
    found: list[Bottleneck] = []
    for task in _open_plain(snap):
        seen: set[int] = set()
        stack = list(dependents.get(task.id, ()))
        while stack:
            nxt = stack.pop()
            if nxt in seen or nxt == task.id:
                continue
            seen.add(nxt)
            stack.extend(dependents.get(nxt, ()))
        last_move = max(snap.touched.get(task.id, 0), task.created_utc)
        idle = (snap.today - _day_of(last_move, snap.tz)).days
        holds_up = len(seen) >= BLOCKED_MIN_DEPENDENTS and unmet[task.id] == 0
        waiting = task.waiting_phrase
        if (holds_up or waiting) and idle >= BLOCKED_IDLE_DAYS:
            evidence = {"dependents": len(seen), "idle_days": idle, "waiting_on": waiting, "task_ids": [task.id]}
            found.append(_make("blocked_chain", "task", (task.id,), evidence, len(seen) + idle // 7))
    return found


# --------------------------------------------------------------------------- 4. dependency cycle and inversion


def detect_dependency_problems(snap: Snapshot) -> list[Bottleneck]:
    active = [t for t in snap.tasks if t.status == "active"]
    ids = {t.id for t in active}
    waits: dict[int, list[int]] = defaultdict(list)
    for task_id, dep_id in snap.deps:
        if task_id in ids and dep_id in ids:
            waits[task_id].append(dep_id)
    plan = [
        PlanTask(
            id=t.id,
            title=t.title,
            estimate_min=t.estimate_min or DEFAULT_ESTIMATE_MIN,
            due_date=t.due_date,
            depends_on=tuple(sorted(waits.get(t.id, ()))),
        )
        for t in sorted(active, key=lambda t: t.id)
    ]
    due = {t.id: t.due_date for t in active}
    found: list[Bottleneck] = []
    for c in conflicts.detect_dependency_cycles(plan):
        found.append(
            _make(
                "dependency_cycle",
                "tasks",
                tuple(c.ids),
                {"size": len(c.ids), "task_ids": list(c.ids)},
                len(c.ids),
            )
        )
    for c in conflicts.detect_dependency_inversions(plan):
        task_id, prereq_id = c.ids
        task_due, prereq_due = due[task_id], due[prereq_id]
        if task_due is None or prereq_due is None:  # pragma: no cover - the detector only reports dated pairs
            continue
        gap = (prereq_due - task_due).days
        evidence = {
            "task_due": task_due.isoformat(),
            "prereq_due": prereq_due.isoformat(),
            "days_between": gap,
            "task_ids": [task_id, prereq_id],
        }
        found.append(_make("dependency_inversion", "tasks", (task_id, prereq_id), evidence, gap))
    return found


# --------------------------------------------------------------------------- 5. overloaded_days


def detect_overloaded_days(snap: Snapshot) -> list[Bottleneck]:
    days = [snap.today + timedelta(days=i) for i in range(OVERLOAD_WINDOW_DAYS)]
    caps = {d: capacity.daily_capacity(d, snap.cap, snap.overrides) for d in days}
    over = [d for d in days if snap.planned_min.get(d, 0) > caps[d]]
    unscheduled = [
        t.estimate_min or DEFAULT_ESTIMATE_MIN
        for t in _open_plain(snap)
        if t.id not in snap.scheduled_ids and t.due_date is not None and t.due_date <= days[-1]
    ]
    report = capacity.demand_vs_capacity(unscheduled, days, snap.cap, snap.overrides, snap.buffer)
    demand = sum(snap.planned_min.get(d, 0) for d in days) + report.demand_min
    by_days = len(over) >= OVERLOAD_DAYS_MIN
    by_week = demand > report.capacity_min
    if not (by_days or by_week):
        return []
    evidence = {
        "window_days": OVERLOAD_WINDOW_DAYS,
        "over_cap_day_count": len(over),
        "days": [
            {
                "date": d.isoformat(),
                "planned_min": snap.planned_min.get(d, 0),
                "cap_min": math.floor(caps[d] + 1e-9),
            }
            for d in over
        ],
        "demand_min": demand,
        "capacity_min": report.capacity_min,
        "shortfall_min": max(demand - report.capacity_min, 0),
        "trigger": "both" if by_days and by_week else "days" if by_days else "week",
    }
    return [_make("overloaded_days", "plan", (), evidence, len(over), tail="")]


# --------------------------------------------------------------------------- 6. stalled_project


def detect_stalled_projects(snap: Snapshot) -> list[Bottleneck]:
    found: list[Bottleneck] = []
    for project in sorted(snap.projects, key=lambda p: p.id):
        if project.status != "active":
            continue
        age = (snap.today - _day_of(project.created_utc, snap.tz)).days
        if age < STALLED_MIN_AGE_DAYS:
            continue
        mine = [t for t in snap.tasks if t.project_id == project.id]
        if any(t.status == "active" for t in mine):
            continue
        evidence = {
            "age_days": age,
            "done_count": sum(1 for t in mine if t.status == "done"),
            "someday_count": sum(1 for t in mine if t.status == "someday"),
            "project_ids": [project.id],
        }
        found.append(_make("stalled_project", "project", (project.id,), evidence, age // 7))
    return found


# --------------------------------------------------------------------------- 7. untouched_goal


def detect_untouched_goals(snap: Snapshot) -> list[Bottleneck]:
    found: list[Bottleneck] = []
    for goal in sorted(snap.goals, key=lambda g: g.id):
        if goal.status != "active":
            continue
        project_ids = {p.id for p in snap.projects if p.goal_id == goal.id and p.status != "dropped"}
        mine = [t for t in snap.tasks if t.project_id in project_ids]
        last = max([goal.created_utc, *(snap.touched.get(t.id, 0) for t in mine)])
        last_day = _day_of(last, snap.tz)
        days = (snap.today - last_day).days
        if days >= UNTOUCHED_GOAL_DAYS:
            evidence = {
                "days_untouched": days,
                "last_activity": last_day.isoformat(),
                "active_task_count": sum(1 for t in mine if t.status == "active"),
                "goal_ids": [goal.id],
            }
            found.append(_make("untouched_goal", "goal", (goal.id,), evidence, days // 7))
    return found


# --------------------------------------------------------------------------- 8. deadline_risk


def detect_deadline_risk(snap: Snapshot) -> list[Bottleneck]:
    found: list[Bottleneck] = []
    for goal in sorted(snap.goals, key=lambda g: g.id):
        if goal.status != "active" or goal.target_date is None or goal.target_date < snap.today:
            continue
        project_ids = {p.id for p in snap.projects if p.goal_id == goal.id and p.status != "dropped"}
        mine = [t for t in _open_plain(snap) if t.project_id in project_ids]
        if not mine:
            continue
        span = (goal.target_date - snap.today).days + 1
        report = capacity.demand_vs_capacity(
            [t.estimate_min or DEFAULT_ESTIMATE_MIN for t in mine],
            [snap.today + timedelta(days=i) for i in range(span)],
            snap.cap,
            snap.overrides,
            snap.buffer,
        )
        if report.shortfall_min > 0:
            evidence = {
                "scope": "goal",
                "target_date": goal.target_date.isoformat(),
                "days": span,
                "demand_min": report.demand_min,
                "capacity_min": report.capacity_min,
                "shortfall_min": report.shortfall_min,
                "task_count": len(mine),
                "goal_ids": [goal.id],
            }
            found.append(_make("deadline_risk", "goal", (goal.id,), evidence, report.shortfall_min // 60))
    by_date: dict[date, list[TaskFact]] = defaultdict(list)
    horizon = snap.today + timedelta(days=DEADLINE_HORIZON_DAYS)
    for t in _open_plain(snap):
        if t.due_date is not None:
            effective = max(t.due_date, snap.today)
            if effective <= horizon:
                by_date[effective].append(t)
    demand = 0
    counted = 0
    for day in sorted(by_date):
        group = by_date[day]
        demand += sum(needed_minutes(t.estimate_min or DEFAULT_ESTIMATE_MIN, snap.buffer) for t in group)
        counted += len(group)
        span = (day - snap.today).days + 1
        available = int(
            sum(capacity.daily_capacity(snap.today + timedelta(days=i), snap.cap, snap.overrides) for i in range(span))
        )
        if demand > available:
            ids = tuple(sorted(t.id for t in group))
            evidence = {
                "scope": "tasks",
                "due_date": day.isoformat(),
                "days": span,
                "demand_min": demand,
                "capacity_min": available,
                "shortfall_min": demand - available,
                "task_count": counted,
                "task_ids": list(ids),
            }
            found.append(_make("deadline_risk", "tasks", ids, evidence, (demand - available) // 60))
            break
    return found


# --------------------------------------------------------------------------- ranking


_RULES = (
    detect_dependency_problems,
    detect_deadline_risk,
    detect_overloaded_days,
    detect_blocked_chain,
    detect_repeat_slip,
    detect_stalled_projects,
    detect_estimate_drift,
    detect_untouched_goals,
)


def detect_all(snap: Snapshot) -> list[Bottleneck]:
    """Every rule, ranked by code severity (highest first), ties by key. Input order never matters."""
    found = [b for rule in _RULES for b in rule(snap)]
    return sorted(found, key=lambda b: (-b.severity, b.key))


# --------------------------------------------------------------------------- fixed neutral wording


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def template_text(b: Bottleneck) -> str:
    """One fixed, neutral sentence or two per rule, built only from the evidence. Used whenever no model text passes."""
    e = b.evidence
    if b.code == "repeat_slip":
        return (
            f"Planned time passed on {e['slip_count']} different days in the last {e['window_days']} days. "
            "A smaller step may fit better."
        )
    if b.code == "estimate_drift":
        where = "in this project" if e["group"] == "project" else f"at {e['band']} energy"
        return f"The last {e['samples']} finished items {where} took about {e['median_ratio']:g} times their estimates."
    if b.code == "blocked_chain":
        if e["dependents"] > 0:
            return (
                f"{_plural(int(e['dependents']), 'other item')} wait on this one, "
                f"and it has not changed in {e['idle_days']} days."
            )
        return f"This is marked as waiting on someone, with no change in {e['idle_days']} days."
    if b.code == "dependency_cycle":
        return f"{e['size']} items each wait on another one in the group, so none of them can start."
    if b.code == "dependency_inversion":
        return f"This item is due {_plural(int(e['days_between']), 'day')} before something it depends on."
    if b.code == "overloaded_days":
        parts: list[str] = []
        if e["trigger"] in ("days", "both"):
            parts.append(
                f"{e['over_cap_day_count']} of the next {e['window_days']} days "
                "hold more planned time than your daily cap."
            )
        if e["trigger"] in ("week", "both"):
            parts.append(
                f"The next {e['window_days']} days need {e['demand_min']} min "
                f"and have room for {e['capacity_min']} min."
            )
        return " ".join(parts)
    if b.code == "stalled_project":
        return f"No next step is planned for this project, which is {_plural(int(e['age_days']), 'day')} old."
    if b.code == "untouched_goal":
        return f"No activity on this goal for {e['days_untouched']} days; the last was on {e['last_activity']}."
    if b.code == "deadline_risk":
        date_key = "target_date" if e["scope"] == "goal" else "due_date"
        what = "of work is planned before" if e["scope"] == "goal" else "of work is due by"
        return f"{e['demand_min']} min {what} {e[date_key]}, with {e['capacity_min']} min of room."
    raise ValueError(f"unknown bottleneck code {b.code!r}")  # pragma: no cover


# --------------------------------------------------------------------------- reading the database


def _quotes(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, str]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(f"SELECT id, source_quote FROM proposals WHERE id IN ({marks})", list(ids)).fetchall()  # noqa: S608
    return {int(r["id"]): str(r["source_quote"] or "") for r in rows}


def load_snapshot(conn: sqlite3.Connection, now: datetime, tz: str, settings: Settings | None = None) -> Snapshot:
    """Read the facts. SELECTs only."""
    held = settings or Settings()
    ctx = replan.context_from_conn(conn, now, tz, held)
    today = utc_to_local(now, tz).date()
    rows = repo.list_rows(conn, "tasks")
    quotes = _quotes(conn, sorted({r["origin_proposal_id"] for r in rows if r["origin_proposal_id"] is not None}))
    tasks = tuple(
        TaskFact(
            id=r["id"],
            title=r["title"],
            project_id=r["project_id"],
            status=r["status"],
            estimate_min=r["estimate_min"],
            energy=r["energy"],
            due_date=date.fromisoformat(r["due_date"]) if r["due_date"] else None,
            created_utc=int(r["created_utc"]),
            completed_utc=None if r["completed_utc"] is None else int(r["completed_utc"]),
            actual_min=r["actual_min"],
            recurring=r["recurrence_id"] is not None,
            waiting_phrase=bool(
                WAITING_PHRASE.search(r["title"]) or WAITING_PHRASE.search(quotes.get(r["origin_proposal_id"], ""))
            ),
        )
        for r in rows
    )
    slips: dict[int, set[str]] = defaultdict(set)
    for e in repo.list_rows(conn, "task_events", where={"event": "slipped"}):
        detail = json.loads(e["detail_json"]) if e["detail_json"] else {}
        day = detail.get("date") if isinstance(detail, dict) else None
        slips[e["task_id"]].add(str(day) if day else _day_of(int(e["created_utc"]), tz).isoformat())
    window = {today + timedelta(days=i) for i in range(OVERLOAD_WINDOW_DAYS)}
    planned: dict[date, int] = defaultdict(int)
    scheduled: set[int] = set()
    for b in repo.list_time_blocks(conn, status="committed", kind="task"):
        day = _day_of(int(b["start_utc"]), tz)
        if day in window:
            planned[day] += (int(b["end_utc"]) - int(b["start_utc"])) // 60
            if b["task_id"] is not None:
                scheduled.add(int(b["task_id"]))
    return Snapshot(
        today=today,
        tz=tz,
        tasks=tasks,
        projects=tuple(
            ProjectFact(r["id"], r["goal_id"], r["title"], r["status"], int(r["created_utc"]))
            for r in repo.list_rows(conn, "projects")
        ),
        goals=tuple(
            GoalFact(
                r["id"],
                r["statement"],
                r["status"],
                int(r["created_utc"]),
                date.fromisoformat(r["target_date"]) if r["target_date"] else None,
            )
            for r in repo.list_rows(conn, "goals")
        ),
        deps=tuple(
            (int(d["task_id"]), int(d["depends_on_id"])) for d in repo.list_rows(conn, "task_deps", order_by="task_id")
        ),
        slip_days={tid: tuple(sorted(days)) for tid, days in slips.items()},
        touched=task_touch_times(conn),
        planned_min=dict(planned),
        scheduled_ids=frozenset(scheduled),
        cap=ctx.cap,
        overrides=ctx.overrides,
        buffer=ctx.buffer,
    )


def detect(conn: sqlite3.Connection, now: datetime, tz: str, settings: Settings | None = None) -> list[Bottleneck]:
    """The ranked bottlenecks in the database right now. Reads only; writes nothing."""
    return detect_all(load_snapshot(conn, now, tz, settings))
