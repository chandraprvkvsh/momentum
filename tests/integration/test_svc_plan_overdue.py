"""D3: 'Plan my day' puts tasks whose date has passed first, uses labelled default working hours when
none are set, never overbooks, and says exactly why something could not be placed and what to change. Fixed clock:
Friday 2026-11-27 10:00 (Europe/London = UTC)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from svc_helpers import BANNED, Env, add_block, add_task

from momentum.services import context, plan, proposals


def seed_availability(env: Env, start: str = "08:00", end: str = "20:00") -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": start, "end": end, "kind": "work"} for d in range(7)], now=env.now
    )


def blocks(env: Env, batch_id: str) -> list[dict[str, object]]:
    got = [p.payload for p in proposals.list_proposals(env.db, batch_id=batch_id)]
    return sorted(got, key=lambda p: int(p["start_utc"]))  # type: ignore[call-overload]


def span(b: dict[str, object]) -> tuple[str, str]:
    return str(b["start_local"])[11:], str(b["end_local"])[11:]


def day_block(env: Env, start_h: float, end_h: float, *, pinned: int = 0, title: str = "Meeting") -> int:
    day = env.now.replace(hour=0, minute=0)
    return add_block(
        env.db,
        None,
        day + timedelta(hours=start_h),
        day + timedelta(hours=end_h),
        kind="fixed",
        title=title,
        pinned=pinned,
    )


def test_golden_25_tasks_6_late_all_late_ones_are_planned_first_with_a_visible_reason(env: Env) -> None:
    """The E2E case: 25 tasks, 6 of them past their date, a conflicting calendar."""
    seed_availability(env)
    day_block(env, 11, 12.5)  # a meeting
    late = [
        add_task(
            env.db,
            f"Late {n}",
            estimate_min=30,
            priority=2,
            due_date=f"2026-11-{19 + n}",
            now=env.now + timedelta(seconds=n),
        )
        for n in range(1, 7)
    ]
    for n in range(7, 11):
        add_task(
            env.db, f"Today {n}", estimate_min=30, priority=1, due_date="2026-11-27", now=env.now + timedelta(seconds=n)
        )
    for n in range(11, 26):  # undated filler: never ahead of dated work
        add_task(env.db, f"Filler {n}", estimate_min=30, priority=1, now=env.now + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    got = blocks(env, res.batch_id)
    late_blocks = [b for b in got if b["task_id"] in late]
    assert {b["task_id"] for b in late_blocks} == set(late), "every late task is placed"
    assert [u for u in res.unplaced if u.task_id in late] == []
    first_new = min(int(b["start_utc"]) for b in got if b["task_id"] not in late)  # type: ignore[call-overload]
    assert max(int(b["start_utc"]) for b in late_blocks) < first_new, (
        "late work takes the nearest free time before new work"
    )  # type: ignore[call-overload]
    assert all("due date" in str(b["reason"]) and "has passed" in str(b["reason"]) for b in late_blocks)
    assert not any(w in str(b["reason"]).lower() for b in late_blocks for w in BANNED)
    assert [(b["title"], *span(b)) for b in got] == [
        ("Late 1", "10:00", "10:39"),
        ("Late 2", "12:40", "13:19"),
        ("Late 3", "13:30", "14:09"),
        ("Late 4", "14:20", "14:59"),
        ("Late 5", "15:10", "15:49"),
        ("Late 6", "16:00", "16:39"),
        ("Today 7", "16:50", "17:29"),
    ], "golden: around the 11:00-12:30 meeting (10 min kept clear), oldest date first, then today's work"
    assert sum(int(b["minutes"]) for b in got) == 273 <= 300  # type: ignore[call-overload]
    assert {u.title for u in res.unplaced} == {"Today 8", "Today 9", "Today 10"}
    assert all("daily limit" in u.reason and "Raise the daily limit" in u.fix for u in res.unplaced)
    print([(b["title"], *span(b)) for b in got], [(u.title, u.reason) for u in res.unplaced])


def test_fresh_install_without_windows_plans_into_labelled_default_hours(env: Env) -> None:
    for n in range(1, 4):
        add_task(env.db, f"Fresh {n}", estimate_min=30, due_date="2026-11-27", now=env.now + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert res.default_windows is True and len(res.proposal_ids) == 3 and res.unplaced == []
    for b in blocks(env, res.batch_id):
        start, end = span(b)
        assert start >= "10:00" and end <= "17:00", "inside the default 09:00-17:00 hours"
    assert plan.schedule_batch_info(env.db, res.batch_id)["default_windows"] is True
    seed_availability(env)
    again = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=None)
    assert again.default_windows is False, "once the owner saved windows, defaults are not used"


def test_default_hours_can_be_kept_as_the_owners_own_windows(env: Env) -> None:
    assert context.get_availability(env.db) == []
    context.use_default_windows(env.db, now=env.now)
    rows = context.get_availability(env.db)
    assert len(rows) == 10 and {r["weekday"] for r in rows} == {0, 1, 2, 3, 4}
    assert {(r["start_local"], r["end_local"]) for r in rows} == {("09:00", "12:00"), ("13:00", "17:00")}
    context.use_default_windows(env.db, now=env.now)
    assert len(context.get_availability(env.db)) == 10, "a second call changes nothing"


def test_never_over_a_calendar_event_a_protected_block_or_quiet_hours(env: Env) -> None:
    seed_availability(env, "08:00", "23:30")
    day_block(env, 10.5, 12, title="Standup")
    day_block(env, 13, 15, pinned=1, title="Protected rest")
    late = env.now.replace(hour=18)
    for n in range(1, 8):
        add_task(env.db, f"Old {n}", estimate_min=60, due_date="2026-11-20", now=env.now + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=late, tz=env.tz)
    fixed = [(10.5, 12), (13, 15)]
    got = blocks(env, res.batch_id)
    assert got, "something is placed in the evening"
    for b in got:
        start = datetime.fromtimestamp(int(b["start_utc"]), UTC)  # type: ignore[call-overload]
        end = datetime.fromtimestamp(int(b["end_utc"]), UTC)  # type: ignore[call-overload]
        assert start >= late and (end.hour, end.minute) <= (21, 30), "nothing in quiet hours or in the past"
        for f_start, f_end in fixed:
            lo = env.now.replace(hour=0, minute=0) + timedelta(hours=f_start)
            hi = env.now.replace(hour=0, minute=0) + timedelta(hours=f_end)
            assert end <= lo or start >= hi
    assert res.unplaced, "seven hours of late work cannot fit before quiet hours"


def test_it_says_exactly_why_and_what_to_change_when_nothing_fits(env: Env) -> None:
    seed_availability(env)
    day_block(env, 10, 20, title="All day workshop")
    t = add_task(env.db, "Squeezed", estimate_min=30, due_date="2026-11-20")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[t])
    [u] = res.unplaced
    assert "no free time today" in u.reason and "due date 2026-11-20 has passed" in u.reason
    assert "Move or shorten an event" in u.fix


def test_it_says_when_there_is_no_working_window_today(env: Env) -> None:
    context.set_availability(env.db, [{"weekday": 0, "start": "09:00", "end": "17:00", "kind": "work"}], now=env.now)
    t = add_task(env.db, "Friday job", estimate_min=30, due_date="2026-11-27")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[t])
    [u] = res.unplaced
    assert u.reason.startswith("no working window today (Friday)")
    assert "Add a window for that day on the Context page" in u.fix


def test_it_says_when_the_estimate_is_too_long(env: Env) -> None:
    seed_availability(env)
    t = add_task(env.db, "Huge", estimate_min=480, due_date="2026-11-27")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[t])
    [u] = res.unplaced
    assert "estimate is too long to fit" in u.reason and "at most 180 min a day" in u.reason
    assert u.fix == "Shrink the estimate, split the task, or free up time."


def test_weekend_default_hours_have_no_window_and_say_so(env: Env) -> None:
    sat = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    t = add_task(env.db, "Weekend job", estimate_min=30, due_date="2026-11-28")
    res = plan.plan_today(env.db, now=sat, tz=env.tz, task_ids=[t])
    assert res.default_windows is True
    [u] = res.unplaced
    assert u.reason.startswith("no working window today (Saturday)")


def test_the_plan_page_shows_the_default_label_the_reason_and_the_fix(env: Env) -> None:
    from momentum.web import views

    t = add_task(env.db, "Old report", estimate_min=30, due_date="2026-11-20")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[t])
    card = views.batch_view(env.db, res.batch_id)["cards"][0]
    assert ("Why this slot", "Its due date (2026-11-20) has passed, so it takes the nearest free time first.") in card[
        "facts"
    ]
