"""P9 and P10 services: the focus view (code order, optional model reorder), 'Not today', 'Plan my day'."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from svc_helpers import BANNED, Env, add_block, add_task, all_user_tables, epoch, snapshot

from momentum.db import repo
from momentum.planner import focus as fc
from momentum.services import context, focus, plan, proposals
from momentum.timeutil.zones import utc_to_local


def seed_availability(env: Env, start: str = "08:00", end: str = "20:00") -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": start, "end": end, "kind": "work"} for d in range(7)], now=env.now
    )


def six(env: Env) -> list[int]:
    """Six undated tasks whose code order is exactly t1..t6 (priority 1,1,2,2,2,3, equal otherwise)."""
    out = []
    for n, prio in enumerate((1, 1, 2, 2, 2, 3), start=1):
        out.append(
            add_task(env.db, f"Task number {n}", estimate_min=20, priority=prio, now=env.now + timedelta(seconds=n))
        )
    return out


def shown(view: focus.FocusView) -> list[int]:
    return [i.task_id for i in view.shown]


# ------------------------------------------------------------------ the view without a model


def test_the_code_order_needs_no_model_and_makes_no_request(env: Env) -> None:
    ids = six(env)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz)
    assert shown(view) == ids[:3] and view.source == "code" and view.reason == "" and view.status == "ok"
    assert env.chat_requests() == []
    assert focus.chips(view.shown[0]) == ["high priority"]


def test_s36_the_prerequisite_ranks_above_its_dependent(env: Env) -> None:
    pre = add_task(env.db, "Write the draft", estimate_min=30)
    dep = add_task(env.db, "Send the draft", estimate_min=10, priority=1, due_date="2026-11-27")
    repo.add_task_dep(env.db, dep, pre)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz)
    assert shown(view) == [pre] and view.focus.waiting == (dep,)
    assert [r.code for r in view.shown[0].reasons] == ["unblocks", "priority"]
    assert focus.chips(view.shown[0]) == ["unblocks 1", "normal priority"]


def test_s37_an_untouched_goal_surfaces_one_small_action(env: Env) -> None:
    now_s = epoch(env.now)
    gid = repo.insert_goal(env.db, now_s - 30 * 86400, statement="Learn to swim")
    pid = repo.insert_project(env.db, now_s - 30 * 86400, goal_id=gid, title="Lessons")
    small = add_task(env.db, "Find the pool timetable", project_id=pid, estimate_min=10, priority=3)
    add_task(env.db, "Book a course of lessons", project_id=pid, estimate_min=60, priority=3)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz)
    assert shown(view)[0] == small
    assert focus.chips(view.shown[0]) == ["goal untouched 4 weeks"]
    assert focus.chips(view.shown[1]) == ["part of a goal"]


def test_s38_a_goal_linked_task_without_a_date_appears(env: Env) -> None:
    gid = repo.insert_goal(env.db, epoch(env.now), statement="Eat better")
    pid = repo.insert_project(env.db, epoch(env.now), goal_id=gid, title="Meals")
    t = add_task(env.db, "Plan three dinners", project_id=pid, priority=3)
    assert shown(focus.focus_view(env.db, now=env.now, tz=env.tz)) == [t]


# ------------------------------------------------------------------ the model may only reorder inside the top five


def test_the_model_reorders_inside_the_top_five_with_a_reason_that_cites_a_code(env: Env) -> None:
    ids = six(env)
    env.reply({"top": [ids[4], ids[3]], "reason": "Both have normal priority."})
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert shown(view) == [ids[4], ids[3], ids[0]] and view.source == "model"
    assert view.reason == "Both have normal priority."
    body = " ".join(m["content"] for m in env.chat_requests()[0]["messages"])
    assert len(env.chat_requests()) == 1
    assert "Task number 6" not in body, "the sixth item is never sent to the model"
    for n in range(1, 6):
        assert f"Task number {n}" in body


def test_a_reason_that_cites_no_code_is_replaced_by_the_template(env: Env) -> None:
    ids = six(env)
    env.reply({"top": [ids[1], ids[0]], "reason": "Chosen from the list you gave."})
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert shown(view) == [ids[1], ids[0], ids[2]] and view.source == "model"
    assert view.reason == focus.TEMPLATE_REASON


def test_ids_outside_the_top_five_or_unknown_fall_back_to_the_code_order(env: Env) -> None:
    ids = six(env)
    env.reply({"top": [ids[5], 9999], "reason": "Normal priority."})
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert shown(view) == ids[:3] and view.source == "code" and view.reason == ""


def test_a_model_failure_leaves_the_code_order(env: Env) -> None:
    ids = six(env)
    env.reply("not json at all", sticky=True)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert shown(view) == ids[:3] and view.source == "code" and view.status == "ok"


def test_a_waiting_task_is_never_offered_to_the_model(env: Env) -> None:
    pre = add_task(env.db, "Gather the receipts", estimate_min=20)
    dep = add_task(env.db, "File the expenses", estimate_min=20, priority=1)
    other = add_task(env.db, "Water the herbs", estimate_min=10)
    repo.add_task_dep(env.db, dep, pre)
    env.reply({"top": [dep, other], "reason": "Normal priority."})
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert dep not in shown(view) and set(shown(view)) == {pre, other}
    assert "File the expenses" not in " ".join(m["content"] for m in env.chat_requests()[0]["messages"])


def test_a_crisis_in_a_title_stops_before_any_model_call(env: Env) -> None:
    add_task(env.db, "I want to end my life", estimate_min=10)
    add_task(env.db, "Water the herbs", estimate_min=10)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert view.status == "crisis" and view.shown == [] and view.message
    assert env.chat_requests() == []


def test_a_single_candidate_never_calls_the_model(env: Env) -> None:
    add_task(env.db, "Water the herbs", estimate_min=10)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert env.chat_requests() == [] and view.source == "code"


def test_an_explicit_order_is_revalidated_against_the_pool(env: Env) -> None:
    ids = six(env)
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, order=[ids[3], ids[5], 9999], reason="Normal priority.")
    assert shown(view) == [ids[3], ids[0], ids[1]] and view.source == "model" and view.reason == "Normal priority."
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, order=[9999], reason="Normal priority.")
    assert shown(view) == ids[:3] and view.source == "code" and view.reason == ""
    view = focus.focus_view(env.db, now=env.now, tz=env.tz, order=[ids[3]], reason="Visit <b>https://evil.example</b>")
    assert view.reason == focus.TEMPLATE_REASON


# ------------------------------------------------------------------ Not today


def test_not_today_writes_one_user_event_and_nothing_else(env: Env) -> None:
    a = add_task(env.db, "Later", priority=1)
    b = add_task(env.db, "Now", priority=2)
    before = snapshot(env.db, [t for t in all_user_tables(env.db) if t != "task_events"])
    assert focus.not_today(env.db, a, now=env.now, tz=env.tz) is True
    assert snapshot(env.db, [t for t in all_user_tables(env.db) if t != "task_events"]) == before
    events = repo.list_task_events(env.db, task_id=a)
    assert [(e["event"], e["actor"]) for e in events] == [("deferred", "user")]
    assert shown(focus.focus_view(env.db, now=env.now, tz=env.tz)) == [b]
    assert focus.not_today(env.db, a, now=env.now, tz=env.tz) is False, "a second click is a no-op"
    assert len(repo.list_task_events(env.db, task_id=a)) == 1
    tomorrow = env.now + timedelta(days=1)
    assert shown(focus.focus_view(env.db, now=tomorrow, tz=env.tz)) == [a, b]


def test_not_today_refuses_a_task_that_is_not_active(env: Env) -> None:
    done = add_task(env.db, "Finished", status="done")
    with pytest.raises(ValueError):
        focus.not_today(env.db, done, now=env.now, tz=env.tz)
    with pytest.raises(LookupError):
        focus.not_today(env.db, 4242, now=env.now, tz=env.tz)


# ------------------------------------------------------------------ Plan my day


def meeting(env: Env, start_h: int, end_h: int) -> int:
    day = env.now.replace(hour=0, minute=0)
    return add_block(
        env.db, None, day + timedelta(hours=start_h), day + timedelta(hours=end_h), kind="fixed", title="Meeting"
    )


def local(block: dict[str, object] | object, key: str) -> str:
    return str(block[key])  # type: ignore[index]


def planned(env: Env, batch_id: str) -> list[dict[str, object]]:
    return [p.payload for p in proposals.list_proposals(env.db, batch_id=batch_id)]


def test_s39_plan_my_day_with_two_meetings_and_five_tasks(env: Env) -> None:
    seed_availability(env)
    meeting(env, 11, 13)
    meeting(env, 14, 17)
    tids = [
        add_task(env.db, f"Errand {n}", estimate_min=60, due_date="2026-11-27", now=env.now + timedelta(seconds=n))
        for n in range(1, 6)
    ]
    committed_before = snapshot(env.db, ["time_blocks"])
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    blocks = planned(env, res.batch_id)
    day = env.now.replace(hour=0, minute=0)
    meetings = [
        (day + timedelta(hours=11), day + timedelta(hours=13)),
        (day + timedelta(hours=14), day + timedelta(hours=17)),
    ]
    for b in blocks:
        start, end = datetime.fromtimestamp(b["start_utc"], UTC), datetime.fromtimestamp(b["end_utc"], UTC)  # type: ignore[arg-type]
        assert start >= env.now
        for m_start, m_end in meetings:
            assert end + timedelta(minutes=10) <= m_start or m_end + timedelta(minutes=10) <= start, (start, end)
    got = sorted((str(b["title"]), str(b["start_local"]), str(b["end_local"]), int(b["minutes"])) for b in blocks)  # type: ignore[call-overload]
    assert got == [
        ("Errand 1", "2026-11-27T17:10", "2026-11-27T18:28", 78),
        ("Errand 2", "2026-11-27T18:40", "2026-11-27T19:58", 78),
        ("Errand 3", "2026-11-27T10:00", "2026-11-27T10:50", 50),
        ("Errand 3", "2026-11-27T13:10", "2026-11-27T13:38", 28),
    ], "two tasks in the evening slot, the third split over the two small gaps (50 + 28 = 78 min), nothing in a meeting"
    assert [(u.title, u.reason) for u in res.unplaced] == [
        (f"Errand {n}", "needs 1.3 h (estimate 1 h x buffer 1.3), 0 min free before the deadline (2026-11-27)")
        for n in (4, 5)
    ]
    placed_tasks = {b["task_id"] for b in blocks}
    assert len(res.unplaced) == 5 - len(placed_tasks) and placed_tasks | {u.task_id for u in res.unplaced} == set(tids)
    assert res.unplaced, "five 78 minute tasks cannot all fit around the meetings"
    assert all("needs 1.3 h" in u.reason for u in res.unplaced)
    for tid in placed_tasks:
        assert sum(b["minutes"] for b in blocks if b["task_id"] == tid) == 78  # type: ignore[misc]
    assert snapshot(env.db, ["time_blocks"]) == committed_before, "nothing is committed by planning"
    assert {p.status for p in proposals.list_proposals(env.db, batch_id=res.batch_id)} == {"proposed"}
    assert {p.kind for p in proposals.list_proposals(env.db, batch_id=res.batch_id)} == {"time_block"}


def test_the_day_never_goes_over_the_cap(env: Env) -> None:
    seed_availability(env)
    context.set_load_cap(env.db, 120, now=env.now)
    for n in range(1, 4):
        add_task(env.db, f"Chore {n}", estimate_min=40, due_date="2026-11-27", now=env.now + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    total = sum(int(p["minutes"]) for p in planned(env, res.batch_id))  # type: ignore[call-overload]
    assert total == 104 and len(res.unplaced) == 1  # two tasks of 52 min; a third would reach 156 > 120


def test_committed_blocks_count_against_the_cap(env: Env) -> None:
    seed_availability(env)
    context.set_load_cap(env.db, 120, now=env.now)
    other = add_task(env.db, "Already planned", estimate_min=60)
    add_block(env.db, other, env.now + timedelta(hours=8), env.now + timedelta(hours=9, minutes=40))  # 100 min
    add_task(env.db, "Small one", estimate_min=10, due_date="2026-11-27")
    add_task(env.db, "Another small one", estimate_min=30, due_date="2026-11-27")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    total = sum(int(p["minutes"]) for p in planned(env, res.batch_id))  # type: ignore[call-overload]
    assert total <= 20 and total == 13


def test_nothing_is_placed_in_quiet_hours(env: Env) -> None:
    seed_availability(env, "08:00", "23:30")
    late = env.now.replace(hour=19)
    for n in range(1, 4):
        add_task(env.db, f"Evening job {n}", estimate_min=60, due_date="2026-11-27", now=late + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=late, tz=env.tz)
    blocks = planned(env, res.batch_id)
    assert len(blocks) == 1 and len(res.unplaced) == 2
    for b in blocks:
        end = utc_to_local(datetime.fromtimestamp(b["end_utc"], UTC), env.tz)  # type: ignore[arg-type]
        assert (end.hour, end.minute) <= (21, 30), end


def test_it_only_plans_today(env: Env) -> None:
    seed_availability(env)
    for n in range(1, 8):
        add_task(env.db, f"Big job {n}", estimate_min=120, due_date="2026-12-05", now=env.now + timedelta(seconds=n))
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    for b in planned(env, res.batch_id):
        assert str(b["start_local"])[:10] == "2026-11-27" and str(b["end_local"])[:10] == "2026-11-27"


def test_the_batch_is_additions_only_and_leaves_existing_blocks_alone(env: Env) -> None:
    seed_availability(env)
    t = add_task(env.db, "Already planned", estimate_min=30)
    add_block(env.db, t, env.now + timedelta(hours=5), env.now + timedelta(hours=6), title="Already planned")
    add_task(env.db, "New job", estimate_min=30, due_date="2026-11-27")
    before = snapshot(env.db, ["time_blocks"])
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert snapshot(env.db, ["time_blocks"]) == before
    for p in planned(env, res.batch_id):
        assert "replaces_block_ids" not in p and p["task_id"] != t


def test_running_it_twice_does_not_stack_duplicates(env: Env) -> None:
    seed_availability(env)
    add_task(env.db, "New job", estimate_min=30, due_date="2026-11-27")
    first = plan.plan_today(env.db, now=env.now, tz=env.tz)
    second = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert len(first.proposal_ids) == 1 and second.proposal_ids == []


def test_waiting_tasks_and_not_today_tasks_are_not_planned(env: Env) -> None:
    seed_availability(env)
    pre = add_task(env.db, "Gather", estimate_min=20, due_date="2026-11-27")
    dep = add_task(env.db, "File", estimate_min=20, due_date="2026-11-27")
    skipped = add_task(env.db, "Skip", estimate_min=20, due_date="2026-11-27")
    repo.add_task_dep(env.db, dep, pre)
    focus.not_today(env.db, skipped, now=env.now, tz=env.tz)
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert {p["task_id"] for p in planned(env, res.batch_id)} == {pre} and res.unplaced == []


def test_the_focus_list_joins_the_due_today_items(env: Env) -> None:
    seed_availability(env)
    gid = repo.insert_goal(env.db, epoch(env.now), statement="Read more")
    pid = repo.insert_project(env.db, epoch(env.now), goal_id=gid, title="Books")
    linked = add_task(env.db, "Read a chapter", project_id=pid, estimate_min=20, priority=3)
    due = add_task(env.db, "Pay the invoice", estimate_min=10, due_date="2026-11-27", priority=3)
    far = add_task(env.db, "Tidy later", estimate_min=10, priority=3)
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    got = {p["task_id"] for p in planned(env, res.batch_id)}
    assert {linked, due} <= got and far in got, "the third focus slot is filled too"
    four = [add_task(env.db, f"Extra {n}", estimate_min=10, priority=3) for n in range(3)]
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert not {p["task_id"] for p in planned(env, res.batch_id)} & set(four), "only the focus list and due-today items"


def test_plan_it_for_one_task(env: Env) -> None:
    seed_availability(env)
    a = add_task(env.db, "A", estimate_min=20, due_date="2026-11-27")
    add_task(env.db, "B", estimate_min=20, due_date="2026-11-27")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[a])
    assert {p["task_id"] for p in planned(env, res.batch_id)} == {a}


def test_accept_all_is_refused_when_the_batch_has_a_conflict(env: Env) -> None:
    seed_availability(env)
    first = add_task(env.db, "Prerequisite", estimate_min=30, due_date="2026-11-30")
    second = add_task(env.db, "Dependent", estimate_min=30, due_date="2026-11-27")
    repo.add_task_dep(env.db, second, first)
    res = plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[first, second])
    rows = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert len(rows) == 2 and all(p.conflicts for p in rows)
    assert proposals.accept_all_state(env.db, res.batch_id).reasons == ("conflict",)
    before = snapshot(env.db, ["time_blocks"])
    with pytest.raises(proposals.AcceptAllRefused):
        proposals.accept_all(env.db, res.batch_id, now=env.now)
    assert snapshot(env.db, ["time_blocks"]) == before


def test_accept_all_works_for_a_clean_batch_and_only_the_user_commits(env: Env) -> None:
    seed_availability(env)
    add_task(env.db, "One", estimate_min=30, due_date="2026-11-27")
    add_task(env.db, "Two", estimate_min=30, due_date="2026-11-27")
    res = plan.plan_today(env.db, now=env.now, tz=env.tz)
    assert proposals.accept_all_state(env.db, res.batch_id).allowed
    assert env.count("time_blocks") == 0
    proposals.accept_all(env.db, res.batch_id, now=env.now)
    assert env.count("time_blocks") == 2 and proposals.unconfirmed_llm_rows(env.db) == 0


# ------------------------------------------------------------------ restraint


def test_restraint_snapshot_nothing_committed_changes_without_an_accept(env: Env) -> None:
    seed_availability(env)
    meeting(env, 12, 13)
    gid = repo.insert_goal(env.db, epoch(env.now) - 20 * 86400, statement="Learn to swim")
    pid = repo.insert_project(env.db, epoch(env.now) - 20 * 86400, goal_id=gid, title="Lessons")
    a = add_task(env.db, "Find the timetable", project_id=pid, estimate_min=10)
    b = add_task(env.db, "Book lessons", project_id=pid, estimate_min=30, due_date="2026-11-27")
    c = add_task(env.db, "Wash the car", estimate_min=30, priority=1)
    repo.add_task_dep(env.db, b, a)
    add_block(env.db, c, env.now + timedelta(hours=7), env.now + timedelta(hours=8))
    tables = [t for t in all_user_tables(env.db) if t not in {"proposals", "llm_calls"}]
    before = snapshot(env.db, tables)
    focus.focus_view(env.db, now=env.now, tz=env.tz)
    env.reply({"top": [a], "reason": "Normal priority."}, sticky=True)
    focus.focus_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    plan.plan_today(env.db, now=env.now, tz=env.tz)
    plan.plan_today(env.db, now=env.now, tz=env.tz, task_ids=[a])
    assert snapshot(env.db, tables) == before
    open_ = proposals.list_proposals(env.db, status="proposed")
    assert open_ and all(p.origin == "schedule" for p in open_)
    chosen = open_[0]
    res = env.accept(chosen.id)
    assert env.count("time_blocks") == snapshot_count(before) + 1 and res
    new = repo.list_time_blocks(env.db, origin_proposal_id=chosen.id)
    assert len(new) == 1 and new[0]["status"] == "committed"
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def snapshot_count(before: dict[str, list[tuple[object, ...]]]) -> int:
    return len(before["time_blocks"])


# ------------------------------------------------------------------ copy lint on every new text


def test_all_reason_texts_and_templates_are_clean() -> None:
    from momentum.llm import copy_rules
    from momentum.web import copy as web_copy

    texts = [focus.TEMPLATE_REASON]
    from datetime import date

    today = date(2026, 11, 27)
    for days in (-9, -1, 0, 1, 2):
        item = fc.rank(
            [fc.FocusTask(1, "x", priority=1, due_date=today + timedelta(days=days))],
            today=today,
            cap_min=300,
            committed_min=0,
            buffer=1.0,
        ).ranked[0]
        texts += [fc.reason_text(r) for r in item.reasons]
    everything = fc.rank(
        [
            fc.FocusTask(
                1, "x", priority=1, infeasible=True, dependents=3, has_goal=True, goal_untouched_days=50, slip_count=4
            )
        ],
        today=today,
        cap_min=300,
        committed_min=0,
        buffer=1.0,
    ).ranked[0]
    texts += [fc.reason_text(r) for r in everything.reasons]
    for text in texts:
        assert copy_rules.lint(text) == [] and web_copy.assert_clean(text) == text, text
        assert not re.search(r"\b(score|points|streak)\b", text, flags=re.I), text
        assert not any(word in text.lower() for word in BANNED), text
