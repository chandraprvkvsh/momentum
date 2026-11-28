"""P10: per-goal progress facts computed by code, exact on a fixture."""

from __future__ import annotations

import re
from datetime import timedelta

from svc_helpers import BANNED, Env, add_task, epoch

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm import copy_rules
from momentum.services import goals_progress as gp
from momentum.web import copy as web_copy

DAY = 86400


def done_task(env: Env, title: str, project_id: int, days_ago: int) -> int:
    tid = add_task(env.db, title, project_id=project_id, estimate_min=20)
    at = epoch(env.now) - days_ago * DAY
    with write_tx(env.db):
        repo.update_row(env.db, "tasks", tid, {"status": "done", "completed_utc": at}, now_utc=at)
        repo.add_task_event(env.db, tid, "done", "user", at, {})
    return tid


def fixture(env: Env) -> dict[str, int]:
    now_s = epoch(env.now)
    ids: dict[str, int] = {}
    with write_tx(env.db):
        ids["a"] = repo.insert_goal(env.db, now_s - 40 * DAY, statement="Walk 5 km", target_date="2026-12-07")
        ids["p1"] = repo.insert_project(env.db, now_s, goal_id=ids["a"], title="Weekly walks")
        ids["p2"] = repo.insert_project(env.db, now_s, goal_id=ids["a"], title="Kit")
        ids["b"] = repo.insert_goal(env.db, now_s, statement="Finish the report", target_date="2026-11-28")
        ids["pb"] = repo.insert_project(env.db, now_s, goal_id=ids["b"], title="Chapters")
        ids["c"] = repo.insert_goal(env.db, now_s, statement="Read more")
        ids["d"] = repo.insert_goal(env.db, now_s, statement="Paused one", status="paused")
        ids["e"] = repo.insert_goal(env.db, now_s - 90 * DAY, statement="Old date", target_date="2026-11-01")
        ids["pe"] = repo.insert_project(env.db, now_s, goal_id=ids["e"], title="Leftovers")
    done_task(env, "Walk to the corner", ids["p1"], 7)
    done_task(env, "Walk to the park", ids["p1"], 2)
    ids["a1"] = add_task(env.db, "Walk to the shop", project_id=ids["p1"], estimate_min=60, due_date="2026-12-01")
    ids["a2"] = add_task(env.db, "Plan a 3 km route", project_id=ids["p1"], estimate_min=120, priority=1)
    ids["a3"] = add_task(env.db, "Walk 3 km", project_id=ids["p1"], estimate_min=30)
    repo.add_task_dep(env.db, ids["a3"], ids["a1"])
    add_task(env.db, "Try shoes in town", project_id=ids["p1"], status="someday")
    for n in range(3):
        add_task(env.db, f"Chapter {n}", project_id=ids["pb"], estimate_min=240)
    add_task(env.db, "Tidy loose ends", project_id=ids["pe"], estimate_min=60)
    return ids


def by_goal(env: Env) -> dict[str, gp.GoalProgress]:
    out = gp.goal_progress(env.db, now=env.now, tz=env.tz)
    return {g.statement: g for g in out}


def test_counts_last_activity_and_next_action_are_exact(env: Env) -> None:
    ids = fixture(env)
    got = by_goal(env)
    assert set(got) == {"Walk 5 km", "Finish the report", "Read more", "Old date"}, "paused goals are not listed"
    a = got["Walk 5 km"]
    assert (a.done, a.active, a.someday) == (2, 3, 1)
    assert a.last_activity.isoformat() == "2026-11-25" and a.days_since_activity == 2
    walks, kit = a.projects
    assert (walks.title, walks.done, walks.active, walks.someday) == ("Weekly walks", 2, 3, 1)
    assert walks.next_action == "Walk to the shop", "dated first; the dependent task is not next"
    assert walks.project_id == ids["p1"] and walks.last_activity.isoformat() == "2026-11-25"
    assert (kit.title, kit.done, kit.active, kit.someday, kit.next_action, kit.last_activity) == (
        "Kit",
        0,
        0,
        0,
        None,
        None,
    )


def test_demand_against_capacity_to_the_target_date_is_exact(env: Env) -> None:
    fixture(env)
    got = by_goal(env)
    a = got["Walk 5 km"].demand
    assert a is not None
    # 78 + 156 + 39 min of work (estimate x 1.3); 11 days (27 Nov to 7 Dec inclusive) x 300 min
    assert (a.demand_min, a.capacity_min, a.shortfall_min, a.days) == (273, 3300, 0, 11)
    b = got["Finish the report"]
    assert b.demand is not None and (
        b.demand.demand_min,
        b.demand.capacity_min,
        b.demand.shortfall_min,
        b.demand.days,
    ) == (
        936,
        600,
        336,
        2,
    )
    assert b.days_left == 1 and not b.target_passed
    assert got["Read more"].demand is None and got["Read more"].days_left is None
    old = got["Old date"]
    assert (
        old.target_passed
        and old.demand is not None
        and (old.demand.days, old.demand.capacity_min, old.demand.shortfall_min) == (0, 0, 78)
    )


def test_a_goal_with_nothing_done_says_so_plainly(env: Env) -> None:
    fixture(env)
    c = by_goal(env)["Read more"]
    assert (c.done, c.active, c.someday, c.projects, c.last_activity) == (0, 0, 0, [], None)
    assert gp.fact_lines(c)[:2] == ["0 done, 0 to do, 0 for someday", "No activity yet."]


def test_habits_count_recurring_reminders_of_the_goals_tasks_over_the_last_seven_days(env: Env) -> None:
    ids = fixture(env)
    now_s = epoch(env.now)
    with write_tx(env.db):
        rec = repo.insert_recurrence(
            env.db, now_s, rrule="FREQ=DAILY", dtstart_local="2026-11-01T07:00", time_mode="floating"
        )
        habit = repo.insert_task(
            env.db, now_s, project_id=ids["p1"], title="Walk every morning", next_action="Walk", recurrence_id=rec
        )
        rid = repo.insert_reminder(
            env.db, now_s, task_id=habit, title="Walk every morning", recurrence_id=rec, tz=env.tz, **{"class": "soft"}
        )
        for day, status in (
            ("2026-11-21", "acknowledged"),
            ("2026-11-23", "acknowledged"),
            ("2026-11-25", "acknowledged"),
            ("2026-11-26", "missed"),
            ("2026-11-15", "acknowledged"),
            ("2026-11-24", "cancelled"),
        ):
            repo.insert_instance_once(
                env.db,
                reminder_id=rid,
                occurrence_key=day,
                due_local=f"{day}T07:00",
                tz=env.tz,
                due_utc=now_s,
                status=status,
            )
    a = by_goal(env)["Walk 5 km"]
    assert [(h.title, h.done, h.expected) for h in a.habits] == [("Walk every morning", 3, 4)]
    assert (a.done, a.active, a.someday) == (2, 3, 1), "a habit is not counted as a to-do"
    assert "Walk every morning: 3 of 4 in the last 7 days" in gp.fact_lines(a)


def test_fact_lines_are_plain_facts_with_no_scores_percentages_or_shame(env: Env) -> None:
    fixture(env)
    lines_by_goal = {g.statement: gp.fact_lines(g) for g in gp.goal_progress(env.db, now=env.now, tz=env.tz)}
    a = lines_by_goal["Walk 5 km"]
    assert a[0] == "2 done, 3 to do, 1 for someday"
    assert a[1] == "Last activity 2026-11-25 (2 days ago)."
    assert a[2].startswith("Time to 2026-12-07: ") and a[2].endswith("fits")
    assert (
        lines_by_goal["Finish the report"][2]
        == "Time to 2026-11-28: 15.6 h needed, 10 h available over 2 days: 5.6 h more than fits"
    )
    for lines in lines_by_goal.values():
        for line in lines:
            assert "%" not in line and copy_rules.lint(line) == [] and web_copy.assert_clean(line) == line
            assert not any(w in line.lower() for w in BANNED)
            assert not re.search(r"\b(score|streak|points|rank)", line, flags=re.I)
    assert "has passed" in " ".join(lines_by_goal["Old date"])


def test_progress_writes_nothing(env: Env) -> None:
    fixture(env)
    from svc_helpers import all_user_tables, snapshot

    tables = all_user_tables(env.db)
    before = snapshot(env.db, tables)
    gp.goal_progress(env.db, now=env.now, tz=env.tz)
    assert snapshot(env.db, tables) == before


def test_the_clock_decides_not_the_system_time(env: Env) -> None:
    fixture(env)
    later = env.now + timedelta(days=10)
    a = next(g for g in gp.goal_progress(env.db, now=later, tz=env.tz) if g.statement == "Walk 5 km")
    assert a.days_since_activity == 12 and a.demand is not None and a.demand.days == 1
