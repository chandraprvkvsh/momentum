"""Per-goal progress, computed by code and shown as plain facts (ADDENDUM-3 D4).

For each active goal: tasks done, active and set aside for someday; the date of the last activity; the next step of each
project; the time the open work needs against the time left to the target date; and habit counts for the last 7 days.
There are no percentages, no scores and no colours for "bad". Demand uses the same estimate x buffer and daily cap as
the planner. Capacity is the whole day capacity before any other work, so two goals can both "fit" the same hours.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from momentum.config import Settings
from momentum.db import repo
from momentum.planner import capacity, replan
from momentum.planner.focus import task_touch_times
from momentum.services import context
from momentum.timeutil.zones import utc_to_local

__all__ = ["GoalProgress", "HabitFact", "ProjectProgress", "fact_lines", "goal_progress"]

HABIT_DAYS = 7


@dataclass(frozen=True, slots=True)
class HabitFact:
    title: str
    done: int
    expected: int


@dataclass(frozen=True, slots=True)
class ProjectProgress:
    project_id: int
    title: str
    status: str
    done: int
    active: int
    someday: int
    next_action: str | None
    last_activity: date | None


@dataclass(frozen=True, slots=True)
class GoalProgress:
    goal_id: int
    statement: str
    target_date: str | None
    done: int
    active: int
    someday: int
    last_activity: date | None
    days_since_activity: int | None
    projects: list[ProjectProgress]
    demand: capacity.DemandReport | None
    days_left: int | None
    target_passed: bool
    habits: list[HabitFact]


def _local_date(utc: int, tz: str) -> date:
    return utc_to_local(datetime.fromtimestamp(utc, UTC), tz).date()


def goal_progress(
    db: sqlite3.Connection, *, now: datetime, tz: str, settings: Settings | None = None
) -> list[GoalProgress]:
    """Facts for every active goal, oldest first. Reads only; writes nothing."""
    held = settings or context.get_settings(db)
    ctx = replan.context_from_conn(db, now, tz, held)
    today = _local_date(int(now.timestamp()), tz)
    tasks = {r["id"]: r for r in repo.list_rows(db, "tasks")}
    unmet: dict[int, int] = {}
    for d in repo.list_rows(db, "task_deps", order_by="task_id"):
        dep = tasks.get(d["depends_on_id"])
        if dep is not None and dep["status"] in ("active", "someday"):
            unmet[d["task_id"]] = unmet.get(d["task_id"], 0) + 1
    touch = task_touch_times(db)
    window_start = (today - timedelta(days=HABIT_DAYS - 1)).isoformat()
    out: list[GoalProgress] = []
    for goal in repo.list_goals(db, status="active"):
        projects: list[ProjectProgress] = []
        goal_tasks: list[sqlite3.Row] = []
        for project in repo.list_projects(db, goal_id=goal["id"]):
            if project["status"] == "dropped":
                continue
            mine = [t for t in tasks.values() if t["project_id"] == project["id"]]
            goal_tasks.extend(mine)
            plain = [t for t in mine if t["recurrence_id"] is None]
            open_ = [t for t in plain if t["status"] == "active" and unmet.get(t["id"], 0) == 0]
            open_.sort(key=lambda t: (t["due_date"] or "9999-12-31", t["priority"], t["created_utc"], t["id"]))
            times = [touch[t["id"]] for t in plain if t["id"] in touch]
            projects.append(
                ProjectProgress(
                    project_id=project["id"],
                    title=project["title"],
                    status=project["status"],
                    done=sum(1 for t in plain if t["status"] == "done"),
                    active=sum(1 for t in plain if t["status"] == "active"),
                    someday=sum(1 for t in plain if t["status"] == "someday"),
                    next_action=open_[0]["title"] if open_ else None,
                    last_activity=_local_date(max(times), tz) if times else None,
                )
            )
        plain_all = [t for t in goal_tasks if t["recurrence_id"] is None]
        activity = [touch[t["id"]] for t in goal_tasks if t["id"] in touch]
        last = _local_date(max(activity), tz) if activity else None
        target = goal["target_date"]
        demand: capacity.DemandReport | None = None
        days_left: int | None = None
        passed = False
        if target:
            target_day = date.fromisoformat(target)
            passed = target_day < today
            span = max((target_day - today).days + 1, 0)
            days_left = max((target_day - today).days, 0)
            estimates = [t["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN for t in plain_all if t["status"] == "active"]
            demand = capacity.demand_vs_capacity(
                estimates, [today + timedelta(days=i) for i in range(span)], ctx.cap, ctx.overrides, ctx.buffer
            )
        habits: list[HabitFact] = []
        task_ids = {t["id"] for t in goal_tasks}
        for reminder in repo.list_reminders(db):
            if reminder["recurrence_id"] is None or reminder["task_id"] not in task_ids:
                continue
            rows = db.execute(
                "SELECT status FROM reminder_instances WHERE reminder_id=? AND status<>'cancelled'"
                " AND substr(due_local,1,10) BETWEEN ? AND ?",
                (reminder["id"], window_start, today.isoformat()),
            ).fetchall()
            if rows:
                habits.append(
                    HabitFact(reminder["title"], sum(1 for r in rows if r["status"] == "acknowledged"), len(rows))
                )
        out.append(
            GoalProgress(
                goal_id=goal["id"],
                statement=goal["statement"],
                target_date=target,
                done=sum(1 for t in plain_all if t["status"] == "done"),
                active=sum(1 for t in plain_all if t["status"] == "active"),
                someday=sum(1 for t in plain_all if t["status"] == "someday"),
                last_activity=last,
                days_since_activity=(today - last).days if last is not None else None,
                projects=projects,
                demand=demand,
                days_left=days_left,
                target_passed=passed,
                habits=habits,
            )
        )
    return out


def _ago(days: int) -> str:
    if days == 0:
        return "today"
    return "1 day ago" if days == 1 else f"{days} days ago"


def fact_lines(g: GoalProgress) -> list[str]:
    """The plain-fact lines shown under a goal. Every number comes from `goal_progress`."""
    lines = [f"{g.done} done, {g.active} to do, {g.someday} for someday"]
    if g.last_activity is None or g.days_since_activity is None:
        lines.append("No activity yet.")
    else:
        lines.append(f"Last activity {g.last_activity.isoformat()} ({_ago(g.days_since_activity)}).")
    if g.target_date and g.demand is not None:
        if g.target_passed:
            lines.append(f"The target date {g.target_date} has passed.")
            if g.active:
                lines.append(f"Open work: {g.demand.describe()}")
        else:
            lines.append(f"Time to {g.target_date}: {g.demand.describe()}")
    for habit in g.habits:
        lines.append(f"{habit.title}: {habit.done} of {habit.expected} in the last {HABIT_DAYS} days")
    return lines
