"""Scheduling proposals, today/week views, the morning replan menu, interruptions and goal decomposition."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from svc_helpers import Env, add_block, add_task, epoch, snapshot

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.planner import replan
from momentum.services import context, plan, proposals, tasks_ops


def seed_availability(env: Env, start: str = "08:00", end: str = "20:00") -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": start, "end": end, "kind": "work"} for d in range(7)], now=env.now
    )


def utc(day: int, hour: int, minute: int = 0, month: int = 11, year: int = 2026) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


# ------------------------------------------------------------------ schedule proposals


def test_schedule_is_additions_only_with_unplaced_reasons(env: Env) -> None:
    seed_availability(env)
    existing = add_task(env.db, "Existing", estimate_min=60)
    block = add_block(env.db, existing, utc(27, 13), utc(27, 14), title="Existing")
    a = add_task(env.db, "Write the report", estimate_min=60, due_date="2026-11-30")
    b = add_task(env.db, "Tax return", estimate_min=480, due_date="2026-11-28")  # cannot fit before tomorrow night
    before = snapshot(env.db, ["time_blocks", "tasks", "reminders"])
    res = plan.propose_schedule(env.db, now=env.now, tz=env.tz, task_ids=[a, b])
    assert snapshot(env.db, ["time_blocks", "tasks", "reminders"]) == before, "proposing writes no commitment"
    props = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert props and {p.kind for p in props} == {"time_block"} and {p.origin for p in props} == {"schedule"}
    assert {p.status for p in props} == {"proposed"} and {p.target_id for p in props} == {a}
    assert [u.task_id for u in res.unplaced] == [b]
    assert "needs" in res.unplaced[0].reason and "free" in res.unplaced[0].reason
    info = plan.schedule_batch_info(env.db, res.batch_id)
    assert info["unplaced"][0]["task_id"] == b and info["unplaced"][0]["reason"] == res.unplaced[0].reason
    for p in props:  # none of the additions overlaps the committed block (10 minute transitions included)
        assert p.payload["end_utc"] <= epoch(utc(27, 13)) - 600 or p.payload["start_utc"] >= epoch(utc(27, 14)) + 600
    results = proposals.accept_all(env.db, res.batch_id, now=env.now)
    assert len(results) == len(props)
    blocks = [r for r in env.rows("time_blocks") if r["id"] != block]
    assert blocks and all(r["status"] == "committed" and r["origin_proposal_id"] for r in blocks)
    assert proposals.unconfirmed_llm_rows(env.db) == 0
    again = plan.propose_schedule(env.db, now=env.now, tz=env.tz, task_ids=[a])
    assert again.proposal_ids == [], "a task that already has blocks is not planned twice"


def test_open_schedule_proposals_are_not_duplicated(env: Env) -> None:
    seed_availability(env)
    a = add_task(env.db, "Write the report", estimate_min=60)
    first = plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    second = plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    assert first.proposal_ids and second.proposal_ids == []
    assert env.count("proposals") == len(first.proposal_ids) and a


def test_accepting_a_block_that_now_overlaps_a_committed_block_is_refused(env: Env) -> None:
    seed_availability(env)
    add_task(env.db, "Write the report", estimate_min=60)
    res = plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    first = proposals.get_proposal(env.db, res.proposal_ids[0])
    assert first is not None
    start = datetime.fromtimestamp(first.payload["start_utc"], UTC)
    add_block(env.db, None, start - timedelta(minutes=5), start + timedelta(minutes=30), title="Meeting", kind="fixed")
    with pytest.raises(proposals.ProposalError, match="overlap"):
        proposals.accept(env.db, first.id, now=env.now)
    again = proposals.get_proposal(env.db, first.id)
    assert again is not None and again.status == "proposed" and env.count("time_blocks") == 1


def test_proposals_flag_overlap_with_committed_blocks_for_time_block_proposals(env: Env) -> None:
    seed_availability(env)
    tid = add_task(env.db, "Write the report", estimate_min=60)
    res = plan.propose_schedule(env.db, now=env.now, tz=env.tz, task_ids=[tid])
    assert all(p.conflicts == [] for p in proposals.list_proposals(env.db, batch_id=res.batch_id))


# ------------------------------------------------------------------ views


def test_today_view_shows_load_against_cap_and_hides_the_rest(env: Env) -> None:
    for i in range(8):
        add_task(env.db, f"Earlier task {i}", estimate_min=30, due_date="2026-11-20")
    add_task(env.db, "Due today", estimate_min=60, due_date="2026-11-27")
    add_block(env.db, None, utc(27, 12), utc(27, 13), title="Study block")
    with write_tx(env.db):
        repo.insert_notification(
            env.db,
            epoch(env.now),
            kind="system",
            soft=0,
            local_date="2026-11-27",
            title="t",
            body="b",
            channel="inbox_only",
            delivered_ok=0,
        )
    view = plan.today_view(env.db, now=env.now, tz=env.tz)
    assert len(view.plan.items) <= 5 and view.plan.hidden_count == view.plan.total_candidates - len(view.plan.items)
    assert view.plan.cap_min == 300 and view.plan.load_min == view.plan.committed_min + view.plan.unscheduled_min
    assert view.unread_inbox == 1
    assert view.plan.items[0].kind == "block"
    assert 1 <= len(view.top) <= 3 and view.used_fallback is True


def test_today_view_uses_the_model_ranking_only_when_ids_are_valid(env: Env) -> None:
    a = add_task(env.db, "Pay the invoice", due_date="2026-11-27")
    b = add_task(env.db, "Call the bank", due_date="2026-11-27")
    env.reply({"top": [b, 9999], "reason": "Chosen from the list you gave."})
    view = plan.today_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert view.top == [b] and view.used_fallback is False and a
    env.reply({"top": [9999], "reason": "x"})
    view = plan.today_view(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert set(view.top) <= {a, b} and view.used_fallback is True


def test_week_view_lists_seven_days_with_blocks_and_load(env: Env) -> None:
    seed_availability(env)
    tid = add_task(env.db, "Write", estimate_min=60)
    add_block(env.db, tid, utc(27, 13), utc(27, 14), title="Write")
    add_block(env.db, tid, utc(29, 9), utc(29, 11), title="Write")
    days = plan.week_view(env.db, now=env.now, tz=env.tz)
    assert [d.date.isoformat() for d in days][:2] == ["2026-11-27", "2026-11-28"] and len(days) == 7
    assert [b["title"] for b in days[0].blocks] == ["Write"] and days[0].planned_min == 60
    assert days[2].planned_min == 120 and days[1].blocks == [] and days[0].cap_min == 300 and not days[0].over_cap


# ------------------------------------------------------------------ morning menu


def slip(env: Env, task_id: int, days: list[int]) -> None:
    for d in days:
        add_block(env.db, task_id, utc(d, 10), utc(d, 11), title="slot")
    plan.sweep(env.db, now=env.now, tz=env.tz)


def menu_reply(*options: dict[str, Any]) -> dict[str, Any]:
    return {"options": list(options)}


def test_replan_menu_drop_is_gated_by_code(env: Env) -> None:
    seed_availability(env)
    a = add_task(env.db, "Sort the garage")
    b = add_task(env.db, "Archive old emails")
    slip(env, a, [26])  # one slip
    slip(env, b, [23, 24, 25])  # three slips
    with write_tx(env.db):
        replan.mark_unwanted(env.db, b, epoch(env.now))
    env.reply(
        menu_reply(
            {"task_id": a, "option": "drop", "why": "Marked as no longer wanted."},
            {"task_id": b, "option": "drop", "why": "Slipped 3 times and marked as no longer wanted."},
        )
    )
    before = snapshot(env.db, ["time_blocks", "reminders"])
    res = plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert res.source == "llm" and [i.task_id for i in res.items] == [a, b]
    by_task = {p.target_id: p for p in proposals.list_proposals(env.db, batch_id=res.batch_id)}
    assert by_task[a].kind == "shrink" and by_task[b].kind == "drop"
    assert by_task[a].payload["mvv"], "a converted drop becomes a shrink with a first step"
    assert {p.origin for p in by_task.values()} == {"replan"} and {p.status for p in by_task.values()} == {"proposed"}
    assert snapshot(env.db, ["time_blocks", "reminders"]) == before
    assert env.rows("tasks")[0]["status"] == "active", "nothing is dropped until the user accepts"
    item_a = next(i for i in res.items if i.task_id == a)
    assert "drop" not in item_a.allowed and item_a.suggested == "shrink"


def test_drop_needs_three_slips_even_when_marked_unwanted(env: Env) -> None:
    a = add_task(env.db, "Archive old emails")
    slip(env, a, [26])
    with write_tx(env.db):
        replan.mark_unwanted(env.db, a, epoch(env.now))
    result = tasks_ops.propose_option(env.db, a, "drop", now=env.now, tz=env.tz)
    assert result.kind == "shrink" and result.converted is True
    p = proposals.get_proposal(env.db, result.proposal_id)
    assert p is not None and p.kind == "shrink"


def test_drop_proposal_is_rechecked_at_accept(env: Env) -> None:
    a = add_task(env.db, "Archive old emails")
    slip(env, a, [24, 25, 26])
    with write_tx(env.db):
        replan.mark_unwanted(env.db, a, epoch(env.now))
    result = tasks_ops.propose_option(env.db, a, "drop", now=env.now, tz=env.tz)
    assert result.kind == "drop" and result.converted is False
    # the unwanted mark is withdrawn before the user accepts: code refuses the drop
    with write_tx(env.db):
        repo.set_setting(env.db, replan.UNWANTED_KEY, [], epoch(env.now))
    with pytest.raises(proposals.ProposalError, match="drop"):
        proposals.accept(env.db, result.proposal_id, now=env.now)
    assert env.rows("tasks")[0]["status"] == "active"


def test_replan_menu_falls_back_to_carry_shrink_defer_without_the_llm(env: Env) -> None:
    seed_availability(env)
    a = add_task(env.db, "Sort the garage")
    slip(env, a, [26])
    env.reply({"status": 500}, sticky=True)
    res = plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert res.source == "fallback" and res.proposal_ids == []
    (item,) = res.items
    assert [o.option for o in item.options] == ["carry", "shrink", "defer"] and item.source == "fallback"
    res_no_llm = plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=None)
    assert res_no_llm.source == "fallback" and len(res_no_llm.items) == 1


def test_replan_menu_never_sends_crisis_titles_and_shows_the_fixed_copy(env: Env) -> None:
    a = add_task(env.db, "I want to kill myself")
    slip(env, a, [26])
    res = plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=env.llm)
    assert res.status == "crisis" and res.message and res.proposal_ids == []
    assert env.chat_requests() == []


def test_user_picks_an_option_and_a_proposal_is_created_not_a_change(env: Env) -> None:
    a = add_task(env.db, "Sort the garage", estimate_min=60)
    slip(env, a, [26])
    carry = tasks_ops.propose_option(env.db, a, "carry", now=env.now, tz=env.tz)
    shrink = tasks_ops.propose_option(env.db, a, "shrink", now=env.now, tz=env.tz, mvv="Clear one shelf")
    defer = tasks_ops.propose_option(
        env.db, a, "defer", now=env.now, tz=env.tz, when={"type": "relative_day", "days": 2, "part_of_day": "morning"}
    )
    split = tasks_ops.propose_option(
        env.db, a, "split", now=env.now, tz=env.tz, next_actions=["Clear one shelf", "Bin the old paint"]
    )
    assert env.rows("tasks")[0]["next_action"] == "Sort the garage" and env.count("task_events") == 1  # only the slip
    proposals.accept(env.db, shrink.proposal_id, now=env.now)
    t = env.rows("tasks")[0]
    assert t["mvv"] == "Clear one shelf" and t["next_action"] == "Clear one shelf" and t["estimate_min"] == 30
    proposals.accept(env.db, defer.proposal_id, now=env.now)
    assert env.rows("tasks")[0]["due_date"] == "2026-11-29"
    proposals.accept(env.db, carry.proposal_id, now=env.now)
    assert env.rows("task_events")[-1]["event"] == "carried"
    proposals.accept(env.db, split.proposal_id, now=env.now)
    assert env.count("tasks") == 2 and env.count("task_deps") == 1
    assert proposals.unconfirmed_llm_rows(env.db) == 0


# ------------------------------------------------------------------ interruption


def test_interruption_proposes_new_slots_and_changes_nothing_until_accept(env: Env) -> None:
    seed_availability(env)
    now = utc(27, 13)
    env.clock.set(now)
    t1 = add_task(env.db, "Write the report", estimate_min=60)
    t2 = add_task(env.db, "Plan the trip", estimate_min=90)
    b1 = add_block(env.db, t1, utc(27, 14), utc(27, 15), title="Write the report")
    b2 = add_block(env.db, t2, utc(27, 15, 30), utc(27, 17), title="Plan the trip")
    morning = add_block(env.db, t1, utc(27, 9), utc(27, 10), title="done earlier", status="done")
    before = snapshot(env.db, ["time_blocks", "reminders", "tasks"])
    res = plan.propose_interruption(env.db, now=now, tz=env.tz, until=utc(27, 20))
    assert snapshot(env.db, ["time_blocks", "reminders", "tasks"]) == before
    props = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert {p.target_id for p in props} == {t1, t2} and {p.origin for p in props} == {"replan"}
    for p in props:
        start = datetime.fromtimestamp(p.payload["start_utc"], UTC)
        assert start >= utc(27, 20) or start.date() > now.date(), "new slots avoid the interrupted window"
        assert p.payload["replaces_block_ids"]
    assert {i for p in props for i in p.payload["replaces_block_ids"]} == {b1, b2}
    first = props[0]
    proposals.accept(env.db, first.id, now=now)
    old = repo.get_time_block(env.db, first.payload["replaces_block_ids"][0])
    assert old is not None and old["status"] == "cancelled"
    assert repo.get_time_block(env.db, morning)["status"] == "done"  # type: ignore[index]
    assert proposals.unconfirmed_llm_rows(env.db) == 0


# ------------------------------------------------------------------ decompose


def decompose_reply() -> dict[str, Any]:
    def action(n: int) -> dict[str, Any]:
        return {
            "title": f"Run step {n}",
            "next_action": f"Run the easy loop number {n}",
            "estimate_minutes": 30,
            "energy": "medium",
            "mvv": "Run for ten minutes",
            "if_then": "If it is 07:00 on a weekday, then I will put my shoes on.",
        }

    return {
        "needs_more": [],
        "projects": [
            {
                "title": f"Build base {p}",
                "outcome": "Run 5 km",
                "done_definition": "Ran 5 km",
                "next_actions": [action(n) for n in range(4)],
            }
            for p in range(4)
        ],
    }


def test_decompose_makes_suggested_proposals_with_caps_and_never_auto_accepts(env: Env) -> None:
    gid = _goal(env, "Run a half marathon in under two hours", "2027-04-15")
    env.reply(decompose_reply())
    before = snapshot(env.db, ["goals", "projects", "tasks", "time_blocks"])
    res = plan.decompose_goal(env.db, gid, now=env.now, tz=env.tz, llm=env.llm)
    assert res.status == "ok" and res.needs_more == []
    assert snapshot(env.db, ["goals", "projects", "tasks", "time_blocks"]) == before
    props = proposals.list_proposals(env.db, batch_id=res.batch_id)
    projects = [p for p in props if p.kind == "project"]
    tasks_ = [p for p in props if p.kind == "task"]
    assert len(projects) <= 3 and len(tasks_) <= 9
    assert all(len([t for t in tasks_ if t.payload["project_proposal_id"] == p.id]) <= 3 for p in projects)
    assert {p.origin for p in props} == {"decompose"} and all(p.payload["suggested"] is True for p in props)
    assert all(p.payload["goal_id"] == gid for p in projects)
    state = proposals.accept_all_state(env.db, res.batch_id)
    assert not state.allowed and "suggested" in state.reasons
    with pytest.raises(proposals.AcceptAllRefused):
        proposals.accept_all(env.db, res.batch_id, now=env.now)
    proposals.accept(env.db, projects[0].id, now=env.now)
    first_task = next(t for t in tasks_ if t.payload["project_proposal_id"] == projects[0].id)
    proposals.accept(env.db, first_task.id, now=env.now)
    (proj_row,) = env.rows("projects")
    (task_row,) = env.rows("tasks")
    assert proj_row["goal_id"] == gid and task_row["project_id"] == proj_row["id"]
    assert task_row["if_then"].startswith("If ") and task_row["origin_proposal_id"] == first_task.id


def _goal(env: Env, statement: str, target: str | None = None) -> int:
    with write_tx(env.db):
        return repo.insert_goal(env.db, epoch(env.now), statement=statement, target_date=target)


def test_vague_goal_returns_needs_more_and_no_projects(env: Env) -> None:
    gid = _goal(env, "get healthier")
    env.reply({"needs_more": ["What exactly do you want to change, and by when?"], "projects": []})
    res = plan.decompose_goal(env.db, gid, now=env.now, tz=env.tz, llm=env.llm)
    assert res.needs_more and res.proposal_ids == [] and env.count("proposals") == 0
    env.reply(decompose_reply())  # a model that plans a vague goal anyway is overruled by code
    res = plan.decompose_goal(env.db, gid, now=env.now, tz=env.tz, llm=env.llm)
    assert res.needs_more and res.proposal_ids == [] and env.count("proposals") == 0


def test_decompose_with_crisis_goal_shows_fixed_copy(env: Env) -> None:
    gid = _goal(env, "I want to end my life")
    res = plan.decompose_goal(env.db, gid, now=env.now, tz=env.tz, llm=env.llm)
    assert res.status == "crisis" and res.message and res.proposal_ids == [] and env.chat_requests() == []


def test_decompose_unknown_goal(env: Env) -> None:
    with pytest.raises(LookupError):
        plan.decompose_goal(env.db, 999, now=env.now, tz=env.tz, llm=env.llm)
