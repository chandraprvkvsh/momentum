from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta

import pytest
from planner_helpers import NOW_EPOCH, NY, add_block, add_task, avail, local_utc, snapshot

from momentum.config import Settings
from momentum.db import repo
from momentum.interfaces import FixedBlock
from momentum.planner import capacity
from momentum.planner import placement as pl
from momentum.planner import replan as rp

EVENING = local_utc(NY, 2027, 2, 1, 22, 0)  # Monday night: end-of-day sweep time
MORNING = local_utc(NY, 2027, 2, 2, 8, 0)  # Tuesday morning: the slipped menu


def ctx(now: datetime = MORNING, availability: object = None, **kw: object) -> rp.PlanContext:
    wins = tuple(avail() if availability is None else availability)  # type: ignore[arg-type]
    return rp.PlanContext(now=now, tz=NY, availability=wins, **kw)  # type: ignore[arg-type]


def hour(day: int, h: int, month: int = 2, mi: int = 0) -> datetime:
    return local_utc(NY, 2027, month, day, h, mi)


def slip_n_days(conn: sqlite3.Connection, task_id: int, days: list[tuple[int, int]]) -> None:
    for month, day in days:
        add_block(conn, task_id, hour(day, 9, month), hour(day, 10, month))
    rp.sweep_slipped(conn, EVENING, NY)


# --------------------------------------------------------------------------- end-of-day sweep


def test_sweep_slips_only_past_committed_task_blocks(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "write report", estimate_min=60)
    past = add_block(conn, t, hour(1, 9), hour(1, 10))
    done = add_block(conn, t, hour(1, 11), hour(1, 12), status="done")
    still_running = add_block(conn, t, hour(1, 21), hour(1, 23))  # ends after 22:00
    future = add_block(conn, t, hour(2, 9), hour(2, 10))
    klass = add_block(conn, None, hour(1, 9), hour(1, 12), kind="fixed", title="class")
    swept = rp.sweep_slipped(conn, EVENING, NY)
    assert [s.block_id for s in swept] == [past]
    status = {r["id"]: r["status"] for r in repo.list_time_blocks(conn)}
    assert status == {
        past: "slipped",
        done: "done",
        still_running: "committed",
        future: "committed",
        klass: "committed",
    }
    events = repo.list_task_events(conn, task_id=t, event="slipped")
    assert len(events) == 1 and events[0]["actor"] == "system"
    assert json.loads(events[0]["detail_json"]) == {"block_id": past, "date": "2027-02-01"}
    assert rp.sweep_slipped(conn, EVENING, NY) == []  # idempotent
    assert len(repo.list_task_events(conn, task_id=t, event="slipped")) == 1


def test_sweep_never_moves_a_block_snapshot(conn: sqlite3.Connection) -> None:
    t1 = add_task(conn, "a")
    t2 = add_task(conn, "b")
    add_block(conn, t1, hour(1, 9), hour(1, 10), pinned=1)
    add_block(conn, t2, hour(1, 13), hour(1, 14))
    add_block(conn, t2, hour(3, 13), hour(3, 14))
    add_block(conn, None, hour(1, 8), hour(1, 9), kind="fixed")
    before = snapshot(conn)
    tasks_before, props_before = snapshot(conn, "tasks"), snapshot(conn, "proposals")
    rp.sweep_slipped(conn, EVENING, NY)
    after = snapshot(conn)
    assert len(after) == len(before)
    # columns: everything except status (index 12) and updated_utc is identical row by row
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(time_blocks)")]
    keep = [i for i, c in enumerate(cols) if c not in ("status", "updated_utc")]
    for b, a in zip(before, after, strict=True):
        assert [b[i] for i in keep] == [a[i] for i in keep]
    assert snapshot(conn, "tasks") == tasks_before and snapshot(conn, "proposals") == props_before


def test_sweep_skips_blocks_of_inactive_tasks(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "finished", status="done")
    b = add_block(conn, t, hour(1, 9), hour(1, 10))
    assert rp.sweep_slipped(conn, EVENING, NY) == []
    assert repo.get_time_block(conn, b)["status"] == "committed"  # type: ignore[index]


def test_slip_count_is_distinct_days(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "x")
    add_block(conn, t, hour(1, 9), hour(1, 10))
    add_block(conn, t, hour(1, 13), hour(1, 14))  # same day: counts once
    rp.sweep_slipped(conn, EVENING, NY)
    assert len(repo.list_task_events(conn, task_id=t, event="slipped")) == 2
    assert rp.slip_count(conn, t) == 1


# --------------------------------------------------------------------------- drop gate


@pytest.mark.parametrize(
    ("option", "slips", "unwanted", "expected"),
    [
        ("drop", 3, True, ("drop", False)),
        ("drop", 5, True, ("drop", False)),
        ("drop", 2, True, ("shrink", True)),
        ("drop", 3, False, ("shrink", True)),
        ("drop", 0, False, ("shrink", True)),
        ("carry", 0, False, ("carry", False)),
        ("split", 1, False, ("split", False)),
    ],
)
def test_gate_option(option: str, slips: int, unwanted: bool, expected: tuple[str, bool]) -> None:
    assert rp.gate_option(option, slips=slips, unwanted=unwanted) == expected


def test_gate_rejects_unknown_option() -> None:
    with pytest.raises(ValueError, match="unknown"):
        rp.gate_option("delete", slips=9, unwanted=True)


def test_unwanted_flag_round_trip(conn: sqlite3.Connection) -> None:
    t = add_task(conn)
    assert not rp.is_unwanted(conn, t)
    rp.mark_unwanted(conn, t, NOW_EPOCH)
    rp.mark_unwanted(conn, t, NOW_EPOCH)
    assert rp.is_unwanted(conn, t) and repo.get_setting(conn, rp.UNWANTED_KEY) == [t]


def test_menu_drop_gating_end_to_end(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "old chore", estimate_min=30)
    slip_n_days(conn, t, [(1, 28), (1, 29), (1, 30)])
    assert rp.slip_count(conn, t) == 3
    [item] = rp.slipped_menu(conn, ctx(), {t: "drop"})
    assert item.slips == 3 and not item.unwanted
    assert item.suggested == "shrink" and item.converted_from == "drop"
    assert "drop" not in item.allowed and all(o.option != "drop" for o in item.options)
    rp.mark_unwanted(conn, t, NOW_EPOCH)
    [item] = rp.slipped_menu(conn, ctx(), {t: "drop"})
    assert item.suggested == "drop" and item.converted_from is None and "drop" in item.allowed
    assert [o.option for o in item.options] == ["carry", "shrink", "defer", "drop"]


def test_menu_drop_needs_three_slips_even_if_unwanted(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "chore")
    slip_n_days(conn, t, [(1, 29), (1, 30)])
    rp.mark_unwanted(conn, t, NOW_EPOCH)
    [item] = rp.slipped_menu(conn, ctx(), {t: "drop"})
    assert item.suggested == "shrink" and item.converted_from == "drop" and "drop" not in item.allowed


# --------------------------------------------------------------------------- menu


def test_fallback_menu_is_carry_shrink_defer_with_feasibility(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "write report", estimate_min=60, due_date="2027-02-12")
    add_block(conn, t, hour(1, 9), hour(1, 10))
    rp.sweep_slipped(conn, EVENING, NY)
    [item] = rp.slipped_menu(conn, ctx())
    assert item.task_id == t and item.source == "fallback" and item.suggested is None and item.converted_from is None
    assert [o.option for o in item.options] == ["carry", "shrink", "defer"]
    assert all(o.feasible and o.reason is None and o.adds for o in item.options)
    carry, shrink, defer = item.options
    assert sum((b.end_utc - b.start_utc).total_seconds() for b in carry.adds) == 78 * 60
    assert sum((b.end_utc - b.start_utc).total_seconds() for b in shrink.adds) == 39 * 60  # 30 min x 1.3
    assert min(b.start_utc for b in defer.adds) >= hour(4, 0)  # two days later
    assert all(b.task_id == t for o in item.options for b in o.adds)
    assert "split" in item.allowed


def test_menu_feasibility_uses_place_and_reports_reasons(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "big", estimate_min=160, due_date="2027-02-02")
    add_block(conn, t, hour(1, 9), hour(1, 12))
    rp.sweep_slipped(conn, EVENING, NY)
    [item] = rp.slipped_menu(conn, ctx(now=hour(2, 18)))  # 18:00-20:00 left on Tuesday = 120 min
    by = {o.option: o for o in item.options}
    assert not by["carry"].feasible  # 160 x 1.3 = 208 min
    assert by["carry"].reason == "needs 3.5 h (estimate 2.7 h x buffer 1.3), 2 h free before the deadline (2027-02-02)"
    assert not by["defer"].feasible  # deferring two days lands after the due date
    assert by["shrink"].feasible and by["shrink"].adds  # 80 x 1.3 = 104 min fits in 120


def test_split_option_places_two_halves_for_the_same_task(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "review", estimate_min=120)
    add_block(conn, t, hour(1, 9), hour(1, 11))
    rp.sweep_slipped(conn, EVENING, NY)
    [item] = rp.slipped_menu(conn, ctx(), {t: "split"})
    assert item.suggested == "split" and [o.option for o in item.options] == ["carry", "shrink", "defer", "split"]
    split = item.options[-1]
    assert split.feasible and len(split.adds) >= 2 and {b.task_id for b in split.adds} == {t}
    assert sum((b.end_utc - b.start_utc).total_seconds() for b in split.adds) == 2 * 78 * 60


def test_ignored_llm_choice_falls_back(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "x")
    add_block(conn, t, hour(1, 9), hour(1, 10))
    rp.sweep_slipped(conn, EVENING, NY)
    [item] = rp.slipped_menu(conn, ctx(), {t: "teleport", 999: "carry"})
    assert item.source == "fallback"


def test_resolved_items_leave_the_menu(conn: sqlite3.Connection) -> None:
    t1, t2, t3 = (add_task(conn, f"t{i}") for i in range(3))
    for t in (t1, t2, t3):
        add_block(conn, t, hour(1, 9), hour(1, 10))
    rp.sweep_slipped(conn, EVENING, NY)
    assert {i.task_id for i in rp.slipped_menu(conn, ctx())} == {t1, t2, t3}
    repo.add_task_event(conn, t1, "carried", "user", NOW_EPOCH + 5)
    add_block(conn, t2, hour(3, 9), hour(3, 10))  # a committed block ahead
    repo.update_row(conn, "tasks", t3, {"status": "done"})
    assert rp.slipped_menu(conn, ctx()) == []


def test_menu_for_nothing_slipped_is_empty(conn: sqlite3.Connection) -> None:
    assert rp.slipped_menu(conn, ctx()) == []


# --------------------------------------------------------------------------- scenarios


def test_scenario_19_interruption_gives_proposals_and_changes_nothing(conn: sqlite3.Connection) -> None:
    t1 = add_task(conn, "draft", estimate_min=60)
    t2 = add_task(conn, "email batch", estimate_min=30)
    morning = add_block(conn, None, hour(1, 9), hour(1, 12), kind="fixed", title="meeting")
    a1 = add_block(conn, t1, hour(1, 14), hour(1, 15))
    a2 = add_block(conn, t2, hour(1, 16), hour(1, 17))
    before = snapshot(conn)
    now = hour(1, 13)
    afternoon = {a1, a2}
    committed = [r for r in repo.list_time_blocks(conn, status="committed") if r["id"] not in afternoon]
    fixed = [*pl.fixed_blocks_from_rows(committed), FixedBlock(now, hour(1, 23, mi=59), "sick kid")]
    tasks = [
        pl.PlanTask(id=t1, title="draft", estimate_min=60),
        pl.PlanTask(id=t2, title="email batch", estimate_min=30),
    ]
    proposal = pl.place(tasks, fixed, avail(), 300, 1.3, 7, now=now, tz=NY, quiet=("21:30", "08:00"))
    assert not proposal.unplaced and len(proposal.adds) == 2
    assert all(b.start_utc >= hour(2, 8) for b in proposal.adds)  # after the interruption and quiet hours
    assert snapshot(conn) == before  # time_blocks unchanged until an accepted proposal
    assert repo.get_time_block(conn, morning)["status"] == "committed"  # type: ignore[index]


def test_scenario_20_week_of_slippage_buffer_within_bounds(conn: sqlite3.Connection) -> None:
    for i in range(4):  # 4 done this week, only 4 samples so far: default
        add_task(conn, f"done{i}", estimate_min=60, status="done", actual_min=120, completed_utc=NOW_EPOCH + 100 + i)
    assert capacity.buffer_from_conn(conn, 1.3) == 1.3
    for i in range(6):  # 6 planned blocks slip
        t = add_task(conn, f"slip{i}", estimate_min=30)
        add_block(conn, t, hour(1, 9 + i), hour(1, 10 + i))
    assert len(rp.sweep_slipped(conn, EVENING, NY)) == 6
    assert len(repo.list_task_events(conn, event="slipped")) == 6
    for i in range(10):  # history from earlier weeks at 1.6x
        add_task(conn, f"old{i}", estimate_min=100, status="done", actual_min=160, completed_utc=NOW_EPOCH + i)
    updated = capacity.buffer_from_conn(conn, 1.3)
    assert 1.0 <= updated <= 2.0 and updated == pytest.approx(1.6)
    for i in range(30):  # a bad stretch: everything takes 3x
        add_task(conn, f"bad{i}", estimate_min=40, status="done", actual_min=120, completed_utc=NOW_EPOCH + 1000 + i)
    assert capacity.buffer_from_conn(conn, 1.3) == 2.0


def test_scenario_21_long_absence_today_shows_at_most_five(conn: sqlite3.Connection) -> None:
    back = local_utc(NY, 2027, 2, 22, 8, 0)
    for i in range(30):
        due = date(2027, 2, 1) + timedelta(days=i % 21)
        t = add_task(conn, f"chore {i}", estimate_min=30, due_date=due.isoformat(), priority=1 + i % 3)
        if i < 10:
            add_block(conn, t, hour(1 + i, 9), hour(1 + i, 10))
    add_task(conn, "due today", estimate_min=60, due_date="2027-02-22")
    add_task(conn, "due tomorrow", estimate_min=60, due_date="2027-02-23")
    assert len(rp.sweep_slipped(conn, back, NY)) == 10
    plan = rp.daily_plan(conn, ctx(now=back))
    assert len(plan.items) == 5 and plan.hidden_count == plan.total_candidates - 5 > 0
    assert plan.items[0].title == "due today"
    assert plan.date == date(2027, 2, 22)
    assert plan.load_min == plan.committed_min + plan.unscheduled_min
    assert plan.over_cap_by == max(plan.load_min - plan.cap_min, 0)
    assert plan.items[-1].kind in ("due_earlier", "due_tomorrow")


def test_scenario_8_conflicting_goals_show_numbers_and_never_auto_drop(conn: sqlite3.Connection) -> None:
    days = [date(2027, 2, 1) + timedelta(days=i) for i in range(70)]  # ten weeks to April
    marathon = [60] * 50  # training sessions
    launch = [240] * 80  # app build work
    report = capacity.demand_vs_capacity(marathon + launch, days, 300, buffer=1.3)
    assert report.demand_min == 50 * 78 + 80 * 312 and report.capacity_min == 70 * 300
    assert report.shortfall_min == report.demand_min - report.capacity_min > 0
    assert "more than fits" in report.describe() and "h needed" in report.describe()
    t = add_task(conn, "launch app", estimate_min=240)
    items = rp.slipped_menu(conn, ctx())
    assert items == [] and repo.get_task(conn, t)["status"] == "active"  # type: ignore[index]


# --------------------------------------------------------------------------- daily plan


def test_daily_plan_numbers(conn: sqlite3.Connection) -> None:
    now = hour(2, 7, mi=30)
    t1 = add_task(conn, "deep work", estimate_min=120, due_date="2027-02-02")
    t2 = add_task(conn, "carried one", estimate_min=60)
    t3 = add_task(conn, "tomorrow thing", estimate_min=30, due_date="2027-02-03")
    add_task(conn, "next week", estimate_min=30, due_date="2027-02-09")
    add_task(conn, "no due", estimate_min=30)
    repo.add_task_event(conn, t2, "carried", "user", NOW_EPOCH)
    add_block(conn, t1, hour(2, 9), hour(2, 11), title="deep work")
    add_block(conn, None, hour(2, 12), hour(2, 13), kind="fixed", title="lunch meeting")
    add_block(conn, None, hour(3, 9), hour(3, 10), kind="task")  # tomorrow: not today's
    plan = rp.daily_plan(conn, ctx(now=now))
    assert [i.kind for i in plan.items] == ["block", "block", "carried", "due_tomorrow"]
    assert plan.committed_min == 120 and plan.unscheduled_min == 78 + 39
    assert plan.cap_min == 300 and plan.load_min == 237 and plan.remaining_min == 63 and plan.over_cap_by == 0
    assert plan.total_candidates == 4 and plan.hidden_count == 0
    assert t3 in {i.task_id for i in plan.items}


def test_daily_plan_respects_cap_override_and_reports_overload(conn: sqlite3.Connection) -> None:
    now = hour(2, 7, mi=30)
    for i in range(3):
        add_task(conn, f"due {i}", estimate_min=120, due_date="2027-02-02")
    ov = (capacity.CapacityOverride(date(2027, 2, 2), date(2027, 2, 2), 0.5),)
    plan = rp.daily_plan(conn, ctx(now=now, overrides=ov))
    assert plan.cap_min == 150 and plan.unscheduled_min == 3 * 156
    assert plan.over_cap_by == 3 * 156 - 150 and plan.remaining_min == 0


def test_context_from_conn_reads_settings_rows(conn: sqlite3.Connection) -> None:
    repo.insert_availability(conn, weekday=1, start_local="09:00", end_local="12:00", kind="work")
    repo.insert_capacity_override(conn, start_date="2027-02-01", end_date="2027-02-07", cap_factor=0.5)
    c = rp.context_from_conn(conn, MORNING, NY, Settings(load_cap_min=200, quiet_start="22:00", quiet_end="07:00"))
    assert c.cap == 200 and c.buffer == 1.3 and c.quiet == ("22:00", "07:00")
    assert len(c.availability) == 1 and len(c.overrides) == 1
