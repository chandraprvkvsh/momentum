"""P9: the focus list read from a real database (dependencies, goals, events, blocks, availability)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from planner_helpers import NOW_EPOCH, add_block, add_task

from momentum.config import Settings
from momentum.db import repo
from momentum.planner import focus as fc
from momentum.services import context

TZ = "Europe/London"
NOW = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
DAY = 86400


def snap(conn: sqlite3.Connection, table: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608


def ids(items: object) -> list[int]:
    return [i.task_id for i in items]  # type: ignore[attr-defined]


def codes(item: fc.FocusItem) -> list[str]:
    return [r.code for r in item.reasons]


def load(conn: sqlite3.Connection, now: datetime = NOW) -> fc.FocusList:
    return fc.load(conn, now, TZ, Settings())


def goal_with_project(conn: sqlite3.Connection, created_days_ago: int = 0, **goal: object) -> tuple[int, int]:
    created = NOW_EPOCH_FOR(created_days_ago)
    gid = repo.insert_goal(conn, created, statement="Walk 5 km", **goal)
    pid = repo.insert_project(conn, created, goal_id=gid, title="Weekly walks")
    return gid, pid


def NOW_EPOCH_FOR(days_ago: int) -> int:
    return int(NOW.timestamp()) - days_ago * DAY


def test_only_active_non_recurring_tasks_are_candidates(conn: sqlite3.Connection) -> None:
    a = add_task(conn, "active", estimate_min=30)
    add_task(conn, "someday", status="someday")
    add_task(conn, "done", status="done")
    add_task(conn, "dropped", status="dropped")
    rec = repo.insert_recurrence(
        conn, NOW_EPOCH, rrule="FREQ=DAILY", dtstart_local="2026-11-01T07:00", time_mode="floating"
    )
    add_task(conn, "recurring", recurrence_id=rec)
    assert ids(load(conn).ranked) == [a]


def test_a_task_waiting_on_an_unfinished_prerequisite_is_excluded_until_it_is_done(conn: sqlite3.Connection) -> None:
    pre = add_task(conn, "write the draft", estimate_min=30)
    dep = add_task(conn, "send the draft", estimate_min=10, priority=1, due_date="2026-11-27")
    repo.add_task_dep(conn, dep, pre)
    out = load(conn)
    assert ids(out.shown) == [pre] and out.waiting == (dep,)
    assert codes(out.shown[0]) == ["unblocks", "priority"]
    repo.update_row(conn, "tasks", pre, {"status": "done"}, now_utc=NOW_EPOCH)
    out = load(conn)
    assert ids(out.shown) == [dep] and out.waiting == ()


def test_a_dropped_prerequisite_does_not_block(conn: sqlite3.Connection) -> None:
    pre = add_task(conn, "old step", status="dropped")
    dep = add_task(conn, "next step")
    repo.add_task_dep(conn, dep, pre)
    assert ids(load(conn).ranked) == [dep]


def test_a_no_due_date_task_linked_to_an_active_goal_appears_s38(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn)
    linked = add_task(conn, "walk to the post box", project_id=pid, estimate_min=20)
    add_task(conn, "loose idea", estimate_min=20, priority=3)
    out = load(conn)
    assert ids(out.shown)[0] == linked
    assert codes(out.shown[0]) == ["goal_link", "priority"]
    assert out.shown[0].due_date is None


def test_a_paused_goal_gives_no_goal_link(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn, status="paused")
    add_task(conn, "walk", project_id=pid, priority=3)
    assert codes(load(conn).ranked[0]) == []


def test_untouched_goal_surfaces_exactly_one_small_action_s37(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn, created_days_ago=30)
    big = add_task(conn, "plan the whole route", project_id=pid, estimate_min=120, priority=3)
    small = add_task(conn, "put on the walking shoes", project_id=pid, estimate_min=10, priority=3)
    mid = add_task(conn, "check the weather page", project_id=pid, estimate_min=30, priority=3)
    out = load(conn)
    untouched = {
        i.task_id: dict(r.facts)["untouched_days"]
        for i in out.ranked
        for r in i.reasons
        if r.code == "goal_link" and "untouched_days" in dict(r.facts)
    }
    assert untouched == {small: 30}, "only the smallest next action carries the untouched-goal reason"
    assert ids(out.shown) == [small, big, mid]
    assert {i.task_id: i.score for i in out.ranked} == {small: 20, big: 10, mid: 10}


def test_a_goal_touched_by_a_user_event_is_no_longer_untouched(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn, created_days_ago=30)
    t = add_task(conn, "walk", project_id=pid, priority=3)
    done = add_task(conn, "earlier step", project_id=pid, status="done")
    repo.add_task_event(conn, done, "done", "user", int(NOW.timestamp()) - 3 * DAY, {})
    item = next(i for i in load(conn).ranked if i.task_id == t)
    assert [dict(r.facts).get("untouched_days") for r in item.reasons] == [None]
    assert points(item) == {"goal_link": 10}


def points(item: fc.FocusItem) -> dict[str, int]:
    return {r.code: r.points for r in item.reasons}


def test_a_not_today_deferral_does_not_count_as_touching_the_goal(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn, created_days_ago=30)
    t = add_task(conn, "walk", project_id=pid, priority=3)
    other = add_task(conn, "other walk", project_id=pid, priority=3, estimate_min=60)
    repo.add_task_event(conn, other, "deferred", "user", int(NOW.timestamp()) - DAY, {"not_today": "2026-11-26"})
    item = next(i for i in load(conn).ranked if i.task_id == t)
    assert points(item) == {"goal_link": 20}


def test_carried_counts_slipped_and_carried_events(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "stubborn", priority=3)
    repo.add_task_event(conn, t, "slipped", "system", NOW_EPOCH, {"date": "2026-11-24"})
    assert codes(load(conn).ranked[0]) == []
    repo.add_task_event(conn, t, "carried", "user", NOW_EPOCH, {})
    item = load(conn).ranked[0]
    assert codes(item) == ["carried"] and dict(item.reasons[0].facts)["times"] == 2


def test_a_not_today_event_hides_the_task_for_that_local_day_only(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "later", priority=1)
    other = add_task(conn, "now", priority=2)
    repo.add_task_event(conn, t, "deferred", "user", int(NOW.timestamp()), {"not_today": "2026-11-27"})
    assert ids(load(conn).ranked) == [other]
    assert ids(load(conn, NOW + timedelta(days=1)).ranked) == [t, other]


def test_a_committed_block_today_pins_its_task(conn: sqlite3.Connection) -> None:
    t = add_task(conn, "planned", estimate_min=60)
    add_block(conn, t, NOW + timedelta(hours=3), NOW + timedelta(hours=4), tz=TZ)
    add_block(conn, t, NOW + timedelta(days=1, hours=3), NOW + timedelta(days=1, hours=4), tz=TZ)
    other = add_task(conn, "free", priority=1)
    out = load(conn)
    assert ids(out.pinned) == [t] and ids(out.ranked) == [other] and out.committed_min == 60
    assert out.pinned[0].pinned_minutes == 60 and out.remaining_min == 240


def test_a_fixed_block_is_not_a_pinned_task_but_its_time_is_not_counted_as_load(conn: sqlite3.Connection) -> None:
    add_block(conn, None, NOW + timedelta(hours=1), NOW + timedelta(hours=2), tz=TZ, kind="fixed", title="Dentist")
    t = add_task(conn, "free")
    out = load(conn)
    assert out.pinned == () and ids(out.ranked) == [t] and out.committed_min == 0


def test_infeasible_soon_uses_placement_when_availability_exists(conn: sqlite3.Connection) -> None:
    context.set_availability(
        conn, [{"weekday": d, "start": "08:00", "end": "11:00", "kind": "work"} for d in range(7)], now=NOW
    )
    tight = add_task(conn, "big report", estimate_min=240, due_date="2026-11-27", priority=3)
    fits = add_task(conn, "small note", estimate_min=10, due_date="2026-11-27", priority=3)
    out = load(conn)
    by_id = {i.task_id: i for i in out.ranked}
    assert codes(by_id[tight]) == ["due_soon", "infeasible_soon"] and by_id[tight].score == 75
    assert codes(by_id[fits]) == ["due_soon"]


def test_without_availability_infeasibility_is_unknown_not_assumed(conn: sqlite3.Connection) -> None:
    add_task(conn, "big report", estimate_min=240, due_date="2026-11-27", priority=3)
    assert codes(load(conn).ranked[0]) == ["due_soon"]


def test_dependents_are_counted_among_active_tasks_only(conn: sqlite3.Connection) -> None:
    pre = add_task(conn, "base", priority=3)
    for status in ("active", "active", "done", "dropped"):
        d = add_task(conn, f"dep {status}", status=status, priority=3)
        repo.add_task_dep(conn, d, pre)
    item = next(i for i in load(conn).ranked if i.task_id == pre)
    assert [(r.code, r.points, dict(r.facts)["count"]) for r in item.reasons] == [("unblocks", 20, 2)]


def test_weights_can_be_tuned_in_settings(conn: sqlite3.Connection) -> None:
    a = add_task(conn, "due", priority=3, due_date="2026-11-27")
    b = add_task(conn, "high", priority=1)
    assert ids(load(conn).ranked) == [a, b]
    repo.set_setting(conn, "focus_weights", {"priority_1": 90}, NOW_EPOCH)
    assert ids(load(conn).ranked) == [b, a]
    repo.set_setting(conn, "focus_weights", {"priority_1": "lots", "nonsense": 5, "due_today": -4}, NOW_EPOCH)
    assert ids(load(conn).ranked) == [a, b], "invalid values are ignored, defaults stand"


def test_loading_writes_nothing(conn: sqlite3.Connection) -> None:
    _, pid = goal_with_project(conn, created_days_ago=20)
    pre = add_task(conn, "a", project_id=pid)
    dep = add_task(conn, "b", project_id=pid, due_date="2026-11-27")
    repo.add_task_dep(conn, dep, pre)
    add_block(conn, pre, NOW + timedelta(hours=2), NOW + timedelta(hours=3), tz=TZ)
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    ]
    before = {t: snap(conn, t) for t in tables}
    load(conn)
    load(conn)
    assert {t: snap(conn, t) for t in tables} == before
