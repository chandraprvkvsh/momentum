"""P11: the eight bottleneck rules as pure functions over a Snapshot (ADDENDUM-3 D5).

One positive fixture per rule with exact evidence, boundary tests on every named threshold, false-positive tests
(a healthy plan produces nothing), ranking, templates and the rule that the detector never writes.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from momentum.config import Settings
from momentum.db import repo
from momentum.llm import copy_rules
from momentum.llm.validate import evidence_numbers
from momentum.planner import bottlenecks as bn
from momentum.planner.bottlenecks import (
    Bottleneck,
    GoalFact,
    ProjectFact,
    Snapshot,
    TaskFact,
)

TODAY = date(2026, 11, 27)  # a Friday
NOW = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
DAY = 86400


def ts(days_ago: int) -> int:
    return int(NOW.timestamp()) - days_ago * DAY


def iso(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def T(tid: int, **kw: Any) -> TaskFact:
    fields: dict[str, Any] = {"title": f"task {tid}", "created_utc": ts(1)}
    fields.update(kw)
    return TaskFact(id=tid, **fields)


def S(**kw: Any) -> Snapshot:
    return Snapshot(today=TODAY, tz="Europe/London", **kw)


def only(found: list[Bottleneck]) -> Bottleneck:
    assert len(found) == 1, found
    return found[0]


# ------------------------------------------------------------------ one place for thresholds


def test_every_threshold_is_a_named_constant_in_one_module() -> None:
    assert bn.REPEAT_SLIP_MIN == 3 and bn.REPEAT_SLIP_WINDOW_DAYS == 14
    assert bn.ESTIMATE_DRIFT_RATIO == 1.5 and bn.ESTIMATE_DRIFT_SAMPLES == 10
    assert bn.BLOCKED_MIN_DEPENDENTS == 2 and bn.BLOCKED_IDLE_DAYS == 7
    assert bn.OVERLOAD_DAYS_MIN == 3 and bn.OVERLOAD_WINDOW_DAYS == 7
    assert bn.STALLED_MIN_AGE_DAYS == 3
    assert bn.UNTOUCHED_GOAL_DAYS == 21
    assert bn.DEADLINE_HORIZON_DAYS == 30
    assert set(bn.SEVERITY_BASE) == set(bn.CODES)
    assert len(bn.CODES) == 9, "eight rules; the dependency rule reports a cycle or an inversion"


# ------------------------------------------------------------------ 1. repeat_slip


def test_repeat_slip_positive_with_exact_evidence() -> None:
    snap = S(tasks=(T(1),), slip_days={1: (iso(10), iso(5), iso(1))})
    b = only(bn.detect_repeat_slip(snap))
    assert (b.code, b.subject, b.subject_ids, b.key) == ("repeat_slip", "task", (1,), "repeat_slip:task:1")
    assert b.evidence == {"slip_count": 3, "window_days": 14, "dates": [iso(10), iso(5), iso(1)], "task_ids": [1]}


def test_repeat_slip_boundaries() -> None:
    assert bn.detect_repeat_slip(S(tasks=(T(1),), slip_days={1: (iso(2), iso(1))})) == [], "two slips are not enough"
    oldest_inside = S(tasks=(T(1),), slip_days={1: (iso(13), iso(2), iso(1))})
    assert only(bn.detect_repeat_slip(oldest_inside)).evidence["slip_count"] == 3, "13 days back is inside"
    oldest_outside = S(tasks=(T(1),), slip_days={1: (iso(14), iso(2), iso(1))})
    assert bn.detect_repeat_slip(oldest_outside) == [], "14 days back is outside the 14-day window"
    same_day = S(tasks=(T(1),), slip_days={1: (iso(1), iso(1), iso(1))})
    assert bn.detect_repeat_slip(same_day) == [], "one day counts once"


def test_repeat_slip_ignores_tasks_that_are_not_open_plain_tasks() -> None:
    slips = {i: (iso(3), iso(2), iso(1)) for i in (1, 2, 3, 4)}
    tasks = (
        T(1, status="done"),
        T(2, status="dropped"),
        T(3, status="someday"),
        T(4, recurring=True),
    )
    assert bn.detect_repeat_slip(S(tasks=tasks, slip_days=slips)) == []


# ------------------------------------------------------------------ 2. estimate_drift


def finished(first_id: int, count: int, estimate: int, actual: int, **kw: Any) -> tuple[TaskFact, ...]:
    return tuple(
        T(
            first_id + n,
            status="done",
            estimate_min=estimate,
            actual_min=actual,
            completed_utc=ts(20) + n * 3600,
            **kw,
        )
        for n in range(count)
    )


def test_estimate_drift_project_positive_exact_evidence() -> None:
    snap = S(tasks=finished(1, 10, 60, 90, project_id=7), projects=(ProjectFact(7, None, "Garden", "active", ts(40)),))
    b = only(bn.detect_estimate_drift(snap))
    assert (b.code, b.subject, b.subject_ids, b.key) == ("estimate_drift", "project", (7,), "estimate_drift:project:7")
    assert b.evidence == {
        "group": "project",
        "project_id": 7,
        "samples": 10,
        "median_ratio": 1.5,
        "estimate_total": 600,
        "actual_total": 900,
        "task_ids": list(range(1, 11)),
    }


def test_estimate_drift_energy_band_positive() -> None:
    snap = S(tasks=finished(1, 10, 40, 80, energy="high"))
    b = only(bn.detect_estimate_drift(snap))
    assert (b.subject, b.subject_ids, b.key) == ("energy", (), "estimate_drift:energy:high")
    assert b.evidence["group"] == "energy" and b.evidence["band"] == "high" and b.evidence["median_ratio"] == 2.0


def test_estimate_drift_boundaries() -> None:
    just_under = S(tasks=finished(1, 10, 100, 149, project_id=7))
    assert bn.detect_estimate_drift(just_under) == [], "1.49 is below 1.5"
    exact = S(tasks=finished(1, 10, 100, 150, project_id=7))
    assert only(bn.detect_estimate_drift(exact)).evidence["median_ratio"] == 1.5
    nine = S(tasks=finished(1, 9, 100, 300, project_id=7))
    assert bn.detect_estimate_drift(nine) == [], "nine completions are not enough"


def test_estimate_drift_uses_only_the_last_ten_and_the_median() -> None:
    old_long = finished(1, 5, 60, 300, project_id=7)  # long ago, would raise the median
    recent = tuple(
        T(100 + n, status="done", estimate_min=60, actual_min=60, completed_utc=ts(2) + n, project_id=7)
        for n in range(10)
    )
    assert bn.detect_estimate_drift(S(tasks=(*old_long, *recent))) == []
    one_outlier = tuple(
        T(
            200 + n,
            status="done",
            estimate_min=60,
            actual_min=300 if n == 0 else 60,
            completed_utc=ts(2) + n,
            project_id=7,
        )
        for n in range(10)
    )
    assert bn.detect_estimate_drift(S(tasks=one_outlier)) == [], "one outlier does not move the median"


def test_estimate_drift_ignores_missing_numbers_and_recurring() -> None:
    no_actual = tuple(
        T(n, status="done", estimate_min=60, actual_min=None, completed_utc=ts(3), project_id=7) for n in range(1, 11)
    )
    recurring = finished(50, 10, 60, 200, project_id=7)
    recurring = tuple(
        T(
            t.id,
            status="done",
            estimate_min=60,
            actual_min=200,
            completed_utc=t.completed_utc,
            project_id=7,
            recurring=True,
        )
        for t in recurring
    )
    assert bn.detect_estimate_drift(S(tasks=(*no_actual, *recurring))) == []


# ------------------------------------------------------------------ 3. blocked_chain


def test_blocked_chain_positive_exact_evidence() -> None:
    snap = S(
        tasks=(T(1, created_utc=ts(7)), T(2), T(3)),
        deps=((2, 1), (3, 1)),
    )
    b = only(bn.detect_blocked_chain(snap))
    assert (b.code, b.subject_ids, b.key) == ("blocked_chain", (1,), "blocked_chain:task:1")
    assert b.evidence == {"dependents": 2, "idle_days": 7, "waiting_on": False, "task_ids": [1]}


def test_blocked_chain_boundaries() -> None:
    deps = ((2, 1), (3, 1))
    six_days = S(tasks=(T(1, created_utc=ts(6)), T(2), T(3)), deps=deps)
    assert bn.detect_blocked_chain(six_days) == [], "6 idle days is below 7"
    one_dependent = S(tasks=(T(1, created_utc=ts(30)), T(2)), deps=((2, 1),))
    assert bn.detect_blocked_chain(one_dependent) == [], "one dependent is below 2"
    touched = S(tasks=(T(1, created_utc=ts(30)), T(2), T(3)), deps=deps, touched={1: ts(6)})
    assert bn.detect_blocked_chain(touched) == [], "a recent touch resets the idle count"
    touched_old = S(tasks=(T(1, created_utc=ts(30)), T(2), T(3)), deps=deps, touched={1: ts(9)})
    assert only(bn.detect_blocked_chain(touched_old)).evidence["idle_days"] == 9


def test_blocked_chain_counts_active_dependents_through_the_chain_and_skips_blocked_tasks() -> None:
    chain = S(tasks=(T(1, created_utc=ts(8)), T(2, created_utc=ts(8)), T(3, created_utc=ts(8))), deps=((2, 1), (3, 2)))
    b = only(bn.detect_blocked_chain(chain))
    assert b.subject_ids == (1,) and b.evidence["dependents"] == 2, "task 2 is itself blocked, so only 1 is named"
    done_dependent = S(
        tasks=(T(1, created_utc=ts(8)), T(2), T(3, status="done")),
        deps=((2, 1), (3, 1)),
    )
    assert bn.detect_blocked_chain(done_dependent) == [], "a finished dependent no longer waits"


def test_blocked_chain_waiting_on_someone_variant() -> None:
    waiting = S(tasks=(T(1, created_utc=ts(7), waiting_phrase=True),))
    b = only(bn.detect_blocked_chain(waiting))
    assert b.evidence == {"dependents": 0, "idle_days": 7, "waiting_on": True, "task_ids": [1]}
    fresh = S(tasks=(T(1, created_utc=ts(6), waiting_phrase=True),))
    assert bn.detect_blocked_chain(fresh) == []


def test_blocked_chain_survives_a_cycle() -> None:
    snap = S(
        tasks=(T(1, created_utc=ts(9)), T(2, created_utc=ts(9)), T(3, created_utc=ts(9))), deps=((1, 2), (2, 1), (3, 1))
    )
    bn.detect_blocked_chain(snap)  # must terminate


# ------------------------------------------------------------------ 4. dependency cycle and inversion


def test_dependency_cycle_positive_exact_evidence() -> None:
    snap = S(tasks=(T(1), T(2), T(3), T(4)), deps=((1, 2), (2, 3), (3, 1), (4, 1)))
    b = only(bn.detect_dependency_problems(snap))
    assert (b.code, b.subject, b.subject_ids, b.key) == (
        "dependency_cycle",
        "tasks",
        (1, 2, 3),
        "dependency_cycle:tasks:1-2-3",
    )
    assert b.evidence == {"size": 3, "task_ids": [1, 2, 3]}


def test_no_cycle_for_a_plain_chain() -> None:
    assert bn.detect_dependency_problems(S(tasks=(T(1), T(2), T(3)), deps=((2, 1), (3, 2)))) == []


def test_dependency_inversion_positive_and_boundary() -> None:
    a = T(1, due_date=date(2026, 11, 30))
    b = T(2, due_date=date(2026, 12, 5))
    found = only(bn.detect_dependency_problems(S(tasks=(a, b), deps=((1, 2),))))
    assert (found.code, found.subject_ids, found.key) == (
        "dependency_inversion",
        (1, 2),
        "dependency_inversion:tasks:1-2",
    )
    assert found.evidence == {
        "task_due": "2026-11-30",
        "prereq_due": "2026-12-05",
        "days_between": 5,
        "task_ids": [1, 2],
    }
    same = S(tasks=(T(1, due_date=date(2026, 12, 5)), b), deps=((1, 2),))
    assert bn.detect_dependency_problems(same) == [], "the same day is not an inversion"
    done_prereq = S(tasks=(a, T(2, due_date=date(2026, 12, 5), status="done")), deps=((1, 2),))
    assert bn.detect_dependency_problems(done_prereq) == []


# ------------------------------------------------------------------ 5. overloaded_days


def planned(*minutes: int) -> dict[date, int]:
    return {TODAY + timedelta(days=i): m for i, m in enumerate(minutes)}


def test_overloaded_days_by_days_exact_evidence() -> None:
    snap = S(planned_min=planned(301, 350, 400, 100), cap=300)
    b = only(bn.detect_overloaded_days(snap))
    assert (b.code, b.subject, b.subject_ids, b.key) == ("overloaded_days", "plan", (), "overloaded_days:plan")
    assert b.evidence == {
        "window_days": 7,
        "over_cap_day_count": 3,
        "days": [
            {"date": "2026-11-27", "planned_min": 301, "cap_min": 300},
            {"date": "2026-11-28", "planned_min": 350, "cap_min": 300},
            {"date": "2026-11-29", "planned_min": 400, "cap_min": 300},
        ],
        "demand_min": 1151,
        "capacity_min": 2100,
        "shortfall_min": 0,
        "trigger": "days",
    }


def test_overloaded_days_boundaries() -> None:
    assert bn.detect_overloaded_days(S(planned_min=planned(301, 350), cap=300)) == [], "2 days are not enough"
    assert bn.detect_overloaded_days(S(planned_min=planned(300, 300, 300), cap=300)) == [], "at the cap is not over"
    outside = S(planned_min=planned(301, 301, 0, 0, 0, 0, 0, 301), cap=300)
    assert bn.detect_overloaded_days(outside) == [], "the 8th day is outside the 7-day window"
    inside = S(planned_min=planned(0, 0, 0, 0, 0, 301, 301, 0), cap=300)
    assert bn.detect_overloaded_days(inside) == []
    exactly_three_last = S(planned_min=planned(0, 0, 0, 0, 301, 301, 301), cap=300)
    assert only(bn.detect_overloaded_days(exactly_three_last)).evidence["over_cap_day_count"] == 3


def test_overloaded_days_respects_a_lowered_day() -> None:
    from momentum.planner.capacity import CapacityOverride

    low = (CapacityOverride(TODAY, TODAY, 0.5),)
    snap = S(planned_min=planned(160, 301, 301), cap=300, overrides=low)
    b = only(bn.detect_overloaded_days(snap))
    assert b.evidence["days"][0] == {"date": "2026-11-27", "planned_min": 160, "cap_min": 150}


def test_overloaded_week_by_demand_boundary() -> None:
    # 7 days x 300 = 2100 capacity; planned 2000 across days plus tasks due this week with buffer 1.0
    base = {TODAY + timedelta(days=i): 280 for i in range(7)}  # 1960 planned, no day over
    due = (T(1, due_date=TODAY + timedelta(days=2), estimate_min=140),)
    assert bn.detect_overloaded_days(S(tasks=due, planned_min=base, cap=300, buffer=1.0)) == [], "2100 = 2100 fits"
    bigger = (T(1, due_date=TODAY + timedelta(days=2), estimate_min=141),)
    b = only(bn.detect_overloaded_days(S(tasks=bigger, planned_min=base, cap=300, buffer=1.0)))
    assert b.evidence["trigger"] == "week"
    assert (b.evidence["demand_min"], b.evidence["capacity_min"], b.evidence["shortfall_min"]) == (2101, 2100, 1)
    assert b.evidence["over_cap_day_count"] == 0 and b.evidence["days"] == []


def test_overloaded_week_does_not_double_count_tasks_that_already_have_blocks() -> None:
    base = {TODAY + timedelta(days=i): 280 for i in range(7)}
    scheduled = (T(1, due_date=TODAY + timedelta(days=2), estimate_min=500),)
    snap = S(tasks=scheduled, planned_min=base, cap=300, buffer=1.0, scheduled_ids=frozenset({1}))
    assert bn.detect_overloaded_days(snap) == []


# ------------------------------------------------------------------ 6. stalled_project


def project(pid: int = 5, age: int = 3, status: str = "active", goal: int | None = None) -> ProjectFact:
    return ProjectFact(pid, goal, f"project {pid}", status, ts(age))


def test_stalled_project_positive_exact_evidence() -> None:
    tasks = (T(1, project_id=5, status="done"), T(2, project_id=5, status="done"), T(3, project_id=5, status="someday"))
    b = only(bn.detect_stalled_projects(S(tasks=tasks, projects=(project(),))))
    assert (b.code, b.subject, b.subject_ids, b.key) == (
        "stalled_project",
        "project",
        (5,),
        "stalled_project:project:5",
    )
    assert b.evidence == {"age_days": 3, "done_count": 2, "someday_count": 1, "project_ids": [5]}


def test_stalled_project_boundaries_and_exclusions() -> None:
    assert bn.detect_stalled_projects(S(projects=(project(age=2),))) == [], "younger than 3 days"
    assert only(bn.detect_stalled_projects(S(projects=(project(age=3),)))).evidence["age_days"] == 3
    assert bn.detect_stalled_projects(S(projects=(project(status="paused"),))) == []
    assert bn.detect_stalled_projects(S(projects=(project(status="done"),))) == []
    with_step = S(tasks=(T(1, project_id=5),), projects=(project(),))
    assert bn.detect_stalled_projects(with_step) == []
    repeating = S(tasks=(T(1, project_id=5, recurring=True),), projects=(project(),))
    assert bn.detect_stalled_projects(repeating) == [], "a repeating item is a next step"


# ------------------------------------------------------------------ 7. untouched_goal


def goal(gid: int = 9, age: int = 60, status: str = "active", target: date | None = None) -> GoalFact:
    return GoalFact(gid, f"goal {gid}", status, ts(age), target)


def test_untouched_goal_positive_exact_evidence() -> None:
    snap = S(
        goals=(goal(),),
        projects=(project(5, goal=9, age=60),),
        tasks=(T(1, project_id=5), T(2, project_id=5)),
        touched={1: ts(21)},
    )
    b = only(bn.detect_untouched_goals(snap))
    assert (b.code, b.subject, b.subject_ids, b.key) == ("untouched_goal", "goal", (9,), "untouched_goal:goal:9")
    assert b.evidence == {"days_untouched": 21, "last_activity": iso(21), "active_task_count": 2, "goal_ids": [9]}


def test_untouched_goal_boundaries() -> None:
    twenty = S(goals=(goal(),), projects=(project(5, goal=9),), tasks=(T(1, project_id=5),), touched={1: ts(20)})
    assert bn.detect_untouched_goals(twenty) == [], "20 days is below 21"
    fresh_goal = S(goals=(goal(age=20),))
    assert bn.detect_untouched_goals(fresh_goal) == [], "a goal made 20 days ago, never touched, is not flagged"
    assert only(bn.detect_untouched_goals(S(goals=(goal(age=21),)))).evidence["days_untouched"] == 21
    assert bn.detect_untouched_goals(S(goals=(goal(status="paused"),))) == []
    assert bn.detect_untouched_goals(S(goals=(goal(status="done"),))) == []


def test_untouched_goal_activity_in_any_project_counts() -> None:
    snap = S(
        goals=(goal(),),
        projects=(project(5, goal=9), project(6, goal=9)),
        tasks=(T(1, project_id=5), T(2, project_id=6)),
        touched={1: ts(40), 2: ts(3)},
    )
    assert bn.detect_untouched_goals(snap) == []


# ------------------------------------------------------------------ 8. deadline_risk


def test_deadline_risk_for_a_goal_exact_evidence() -> None:
    # 3 days (today, +1, +2) x 100 = 300 capacity; 2 tasks x 100 min x buffer 1.0 = 200; add a third
    tasks = tuple(T(i, project_id=5, estimate_min=101) for i in (1, 2, 3))
    snap = S(
        goals=(goal(target=TODAY + timedelta(days=2)),),
        projects=(project(5, goal=9),),
        tasks=tasks,
        cap=100,
        buffer=1.0,
    )
    found = bn.detect_deadline_risk(snap)
    goal_risk = next(b for b in found if b.subject == "goal")
    assert (goal_risk.code, goal_risk.subject_ids, goal_risk.key) == ("deadline_risk", (9,), "deadline_risk:goal:9")
    assert goal_risk.evidence == {
        "scope": "goal",
        "target_date": "2026-11-29",
        "days": 3,
        "demand_min": 303,
        "capacity_min": 300,
        "shortfall_min": 3,
        "task_count": 3,
        "goal_ids": [9],
    }


def test_deadline_risk_goal_boundary_and_exclusions() -> None:
    def risk(estimate: int, **kw: Any) -> list[Bottleneck]:
        tasks = tuple(T(i, project_id=5, estimate_min=estimate) for i in (1, 2, 3))
        base = {
            "goals": (goal(target=TODAY + timedelta(days=2)),),
            "projects": (project(5, goal=9),),
            "tasks": tasks,
            "cap": 100,
            "buffer": 1.0,
        }
        base.update(kw)
        return [b for b in bn.detect_deadline_risk(S(**base)) if b.subject == "goal"]

    assert risk(100) == [], "300 needed in 300 available fits"
    assert len(risk(101)) == 1
    assert risk(101, goals=(goal(target=TODAY - timedelta(days=1)),)) == [], "a date that has passed is not a risk"
    assert risk(101, goals=(goal(target=None),)) == []
    assert risk(101, goals=(goal(status="paused", target=TODAY + timedelta(days=2)),)) == []


def test_deadline_risk_for_tasks_reports_the_first_date_that_does_not_fit_only() -> None:
    d1, d2 = TODAY + timedelta(days=1), TODAY + timedelta(days=3)
    tasks = (
        T(1, due_date=d1, estimate_min=100),  # 2 days x 100 = 200 by d1: 100 fits
        T(2, due_date=d2, estimate_min=150),  # by d2: 250 needed, 400 available: fits
        T(3, due_date=d2, estimate_min=151),  # by d2: 401 needed, 400 available: breach
        T(4, due_date=TODAY + timedelta(days=9), estimate_min=500),
    )
    b = only(bn.detect_deadline_risk(S(tasks=tasks, cap=100, buffer=1.0)))
    assert (b.key, b.subject, b.subject_ids) == ("deadline_risk:tasks:2-3", "tasks", (2, 3))
    assert b.evidence == {
        "scope": "tasks",
        "due_date": "2026-11-30",
        "days": 4,
        "demand_min": 401,
        "capacity_min": 400,
        "shortfall_min": 1,
        "task_count": 3,
        "task_ids": [2, 3],
    }


def test_deadline_risk_for_tasks_boundary_and_horizon() -> None:
    d = TODAY + timedelta(days=1)
    assert bn.detect_deadline_risk(S(tasks=(T(1, due_date=d, estimate_min=200),), cap=100, buffer=1.0)) == []
    assert len(bn.detect_deadline_risk(S(tasks=(T(1, due_date=d, estimate_min=201),), cap=100, buffer=1.0))) == 1
    far = TODAY + timedelta(days=bn.DEADLINE_HORIZON_DAYS + 1)
    assert bn.detect_deadline_risk(S(tasks=(T(1, due_date=far, estimate_min=480),), cap=1, buffer=1.0)) == []
    past = T(1, due_date=TODAY - timedelta(days=4), estimate_min=101)
    b = only(bn.detect_deadline_risk(S(tasks=(past,), cap=100, buffer=1.0)))
    assert b.evidence["due_date"] == TODAY.isoformat() and b.evidence["days"] == 1, "an earlier date counts as today"
    assert bn.detect_deadline_risk(S(tasks=(T(1, due_date=d, estimate_min=900, recurring=True),), cap=100)) == []
    assert bn.detect_deadline_risk(S(tasks=(T(1, due_date=d, estimate_min=900, status="done"),), cap=100)) == []


# ------------------------------------------------------------------ ranking


def everything_wrong() -> Snapshot:
    tasks = (
        T(1, created_utc=ts(8)),
        T(2),
        T(3),
        T(4),
        T(5),
        T(6),
        T(7, project_id=7),
        *finished(20, 10, 60, 120, project_id=7),
    )
    return S(
        tasks=tasks,
        projects=(ProjectFact(7, None, "Garden", "active", ts(40)), project(5, goal=None, age=10)),
        goals=(goal(age=40),),
        deps=((2, 1), (3, 1), (5, 6), (6, 5)),
        slip_days={4: (iso(3), iso(2), iso(1))},
        planned_min=planned(400, 400, 400),
        cap=300,
    )


def test_ranking_is_by_code_severity_then_key_and_ignores_input_order() -> None:
    found = bn.detect_all(everything_wrong())
    codes = [b.code for b in found]
    assert codes == [
        "dependency_cycle",
        "overloaded_days",
        "blocked_chain",
        "repeat_slip",
        "stalled_project",
        "estimate_drift",
        "untouched_goal",
    ]
    assert [b.severity for b in found] == sorted((b.severity for b in found), reverse=True)
    reversed_snap = everything_wrong()
    reversed_snap = Snapshot(
        today=reversed_snap.today,
        tz=reversed_snap.tz,
        tasks=tuple(reversed(reversed_snap.tasks)),
        projects=tuple(reversed(reversed_snap.projects)),
        goals=reversed_snap.goals,
        deps=tuple(reversed(reversed_snap.deps)),
        slip_days=reversed_snap.slip_days,
        planned_min=reversed_snap.planned_min,
        cap=reversed_snap.cap,
    )
    assert [b.key for b in bn.detect_all(reversed_snap)] == [b.key for b in found]


def test_a_bigger_problem_ranks_above_a_smaller_one_of_the_same_rule() -> None:
    snap = S(
        tasks=(T(1), T(2)),
        slip_days={1: (iso(3), iso(2), iso(1)), 2: (iso(6), iso(5), iso(4), iso(3), iso(2))},
    )
    assert [b.subject_ids for b in bn.detect_all(snap)] == [(2,), (1,)]


# ------------------------------------------------------------------ false positives


def test_a_healthy_plan_produces_no_bottlenecks() -> None:
    tasks = (
        T(1, project_id=5, due_date=TODAY + timedelta(days=5), estimate_min=45),
        T(2, project_id=5, estimate_min=30),
        T(3, project_id=6, due_date=TODAY + timedelta(days=2), estimate_min=30),
        T(4, status="done", estimate_min=60, actual_min=66, completed_utc=ts(3), project_id=5),
        T(5, status="done", estimate_min=30, actual_min=30, completed_utc=ts(2), project_id=5),
        *finished(30, 10, 60, 66, project_id=6),
    )
    snap = S(
        tasks=tasks,
        projects=(project(5, goal=9, age=30), project(6, goal=9, age=20)),
        goals=(goal(target=TODAY + timedelta(days=90)),),
        deps=((2, 1),),
        slip_days={3: (iso(2),)},
        planned_min=planned(120, 90, 60, 200, 0, 0, 0),
        touched={4: ts(3), 5: ts(2), 1: ts(1)},
        cap=300,
    )
    assert bn.detect_all(snap) == []


def test_an_empty_snapshot_produces_nothing() -> None:
    assert bn.detect_all(S()) == []


# ------------------------------------------------------------------ templates and evidence numbers


def test_every_rule_has_a_neutral_template_that_uses_only_evidence_numbers() -> None:
    found = bn.detect_all(everything_wrong())
    deadline = bn.detect_deadline_risk(
        S(tasks=(T(1, due_date=TODAY + timedelta(days=1), estimate_min=201),), cap=100, buffer=1.0)
    )
    inversion = bn.detect_dependency_problems(
        S(tasks=(T(1, due_date=date(2026, 11, 30)), T(2, due_date=date(2026, 12, 5))), deps=((1, 2),))
    )
    waiting = bn.detect_blocked_chain(S(tasks=(T(1, created_utc=ts(8), waiting_phrase=True),)))
    week = bn.detect_overloaded_days(
        S(tasks=(T(1, due_date=TODAY, estimate_min=2200),), planned_min={}, cap=300, buffer=1.0)
    )
    energy = bn.detect_estimate_drift(S(tasks=finished(1, 10, 40, 80, energy="low")))
    goal_risk = bn.detect_deadline_risk(
        S(
            goals=(goal(target=TODAY + timedelta(days=1)),),
            projects=(project(5, goal=9),),
            tasks=(T(1, project_id=5, estimate_min=500),),
            cap=100,
            buffer=1.0,
        )
    )
    everything = [*found, *deadline, *inversion, *waiting, *week, *energy, *goal_risk]
    assert {b.code for b in everything} == set(bn.CODES)
    for b in everything:
        text = bn.template_text(b)
        assert 0 < len(text) <= 200, (b.code, text)
        assert not copy_rules.lint(text), (b.code, text)
        assert not re.search(r"\b(scores?|streaks?|points|ranking|leaderboard)\b", text, re.I), text
        numbers = {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
        assert numbers <= evidence_numbers(b.evidence), (b.code, text, numbers)


def test_evidence_numbers_walks_values_dates_and_skips_ids() -> None:
    nums = evidence_numbers(
        {
            "slip_count": 3,
            "median_ratio": 1.6,
            "dates": ["2026-11-05", "2026-11-20"],
            "task_ids": [12, 13],
            "project_id": 77,
            "ok": True,
            "days": [{"date": "2026-11-27", "planned_min": 301}],
        }
    )
    assert nums == {3.0, 1.6, 2026.0, 11.0, 5.0, 20.0, 27.0, 301.0}


# ------------------------------------------------------------------ loading from a real database


def test_the_detector_reads_only(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA query_only=ON")
    now = NOW
    assert bn.detect(conn, now, "Europe/London", Settings()) == []
    conn.execute("PRAGMA query_only=OFF")
    repo.insert_task(conn, int(now.timestamp()), title="x", next_action="x")
    conn.execute("PRAGMA query_only=ON")
    bn.detect(conn, now, "Europe/London", Settings())
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM tasks")


def test_blocked_chain_names_the_root_not_a_task_that_is_itself_blocked() -> None:
    old = ts(9)
    snap = S(
        tasks=(T(1, created_utc=old), T(2, created_utc=old), T(3, created_utc=old), T(4, created_utc=old)),
        deps=((2, 1), (3, 2), (4, 2)),
    )
    b = only(bn.detect_blocked_chain(snap))
    assert b.subject_ids == (1,) and b.evidence["dependents"] == 3
