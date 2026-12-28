"""Done with actual minutes, snooze, reschedule-as-proposal, manual add and the unwanted mark."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from svc_helpers import Env, add_block, add_task, epoch, snapshot

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.planner import capacity, replan
from momentum.services import context, proposals, tasks_ops


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def test_done_with_actual_minutes_feeds_the_buffer_samples(env: Env) -> None:
    ids = [add_task(env.db, f"Task {i}", estimate_min=60) for i in range(10)]
    assert capacity.buffer_from_conn(env.db) == 1.3
    results = [tasks_ops.mark_done(env.db, tid, now=env.now, actual_min=90) for tid in ids]
    assert results[0].buffer_before == 1.3 and results[0].samples == 1
    assert results[-1].buffer_after == 1.5 and results[-1].samples == 10
    assert capacity.buffer_from_conn(env.db) == 1.5
    t = repo.get_task(env.db, ids[0])
    assert t is not None and t["status"] == "done" and t["actual_min"] == 90 and t["completed_utc"] == epoch(env.now)
    event = repo.list_task_events(env.db, task_id=ids[0], event="done")[0]
    assert event["actor"] == "user" and '"actual_min": 90' in event["detail_json"]


def test_done_without_actual_minutes_adds_no_sample_and_bad_input_is_refused(env: Env) -> None:
    tid = add_task(env.db, "Task", estimate_min=60)
    with pytest.raises(ValueError, match="actual"):
        tasks_ops.mark_done(env.db, tid, now=env.now, actual_min=0)
    with pytest.raises(ValueError, match="actual"):
        tasks_ops.mark_done(env.db, tid, now=env.now, actual_min=5000)
    res = tasks_ops.mark_done(env.db, tid, now=env.now)
    assert res.samples == 0 and res.buffer_after == 1.3
    with pytest.raises(tasks_ops.TaskStateError):
        tasks_ops.mark_done(env.db, tid, now=env.now)
    with pytest.raises(LookupError):
        tasks_ops.mark_done(env.db, 999, now=env.now)


def test_done_closes_the_tasks_blocks_and_reminders(env: Env) -> None:
    tid = add_task(env.db, "Task", estimate_min=60)
    past = add_block(env.db, tid, utc(27, 8), utc(27, 9), title="Task", status="slipped")
    future = add_block(env.db, tid, utc(28, 8), utc(28, 9), title="Task")
    other = add_block(env.db, None, utc(28, 12), utc(28, 13), title="Class", kind="fixed")
    tasks_ops.mark_done(env.db, tid, now=env.now)
    assert repo.get_time_block(env.db, past)["status"] == "done"  # type: ignore[index]
    assert repo.get_time_block(env.db, future)["status"] == "cancelled"  # type: ignore[index]
    assert repo.get_time_block(env.db, other)["status"] == "committed"  # type: ignore[index]


def test_done_on_a_recurring_task_keeps_the_series_and_acknowledges_the_instance(env: Env) -> None:
    with write_tx(env.db):
        rec = repo.insert_recurrence(
            env.db,
            epoch(env.now),
            rrule="FREQ=DAILY",
            dtstart_local="2026-11-27T09:00",
            tz="Europe/London",
            time_mode="floating",
        )
        tid = repo.insert_task(env.db, epoch(env.now), title="Stretch", next_action="Stretch", recurrence_id=rec)
        rid = repo.insert_reminder(
            env.db,
            epoch(env.now),
            task_id=tid,
            title="Stretch",
            recurrence_id=rec,
            tz="Europe/London",
            **{"class": "soft"},
        )
        inst = repo.insert_instance_once(
            env.db,
            reminder_id=rid,
            occurrence_key="2026-11-27",
            due_local="2026-11-27T09:00",
            tz="Europe/London",
            due_utc=epoch(utc(27, 9)),
            status="delivered",
        )
    tasks_ops.mark_done(env.db, tid, now=env.now)
    t = repo.get_task(env.db, tid)
    assert t is not None and t["status"] == "active"
    assert repo.get_instance(env.db, inst or 0)["status"] == "acknowledged"  # type: ignore[index]
    assert repo.list_reminders(env.db)[0]["active"] == 1


def test_snooze_options_use_the_daemon_helpers(env: Env) -> None:
    options = {o.option: o for o in tasks_ops.snooze_options(now=env.now, tz=env.tz)}
    assert list(options) == ["10m", "1h", "evening", "tomorrow"]
    assert options["10m"].due_local == "2026-11-27T10:10" and options["1h"].due_local == "2026-11-27T11:00"
    assert options["evening"].due_local == "2026-11-27T19:00" and options["tomorrow"].due_local == "2026-11-28T09:00"
    assert all(o.label for o in options.values())


def _instance(env: Env) -> int:
    with write_tx(env.db):
        rid = repo.insert_reminder(
            env.db,
            epoch(env.now),
            title="Call",
            fire_local="2026-11-27T09:00",
            tz="Europe/London",
            **{"class": "explicit"},
        )
        iid = repo.insert_instance_once(
            env.db,
            reminder_id=rid,
            occurrence_key="once",
            due_local="2026-11-27T09:00",
            tz="Europe/London",
            due_utc=epoch(utc(27, 9)),
            status="delivered",
        )
    assert iid is not None
    return iid


def test_snooze_moves_the_instance_counts_and_escalates_after_three(env: Env) -> None:
    iid = _instance(env)
    first = tasks_ops.snooze(env.db, iid, "1h", now=env.now, tz=env.tz)
    assert first.ok and first.snooze_count == 1 and not first.escalated
    row = repo.get_instance(env.db, iid)
    assert row is not None and row["status"] == "pending" and row["due_utc"] == epoch(utc(27, 11))
    tasks_ops.snooze(env.db, iid, "10m", now=env.now, tz=env.tz)
    third = tasks_ops.snooze(env.db, iid, "tomorrow", now=env.now, tz=env.tz)
    assert third.snooze_count == 3 and third.escalated and third.message == "Reschedule, make it smaller, or let it go?"
    with pytest.raises(ValueError, match="snooze option"):
        tasks_ops.snooze(env.db, iid, "next year", now=env.now, tz=env.tz)


def test_snooze_of_an_acknowledged_instance_is_refused_without_error(env: Env) -> None:
    iid = _instance(env)
    assert tasks_ops.acknowledge_instance(env.db, iid, now=env.now) is True
    assert tasks_ops.acknowledge_instance(env.db, iid, now=env.now) is False
    res = tasks_ops.snooze(env.db, iid, "1h", now=env.now, tz=env.tz)
    assert res.ok is False and res.snooze_count == 0


def test_reschedule_with_a_time_creates_a_defer_proposal_and_moves_nothing(env: Env) -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": "08:00", "end": "20:00", "kind": "work"} for d in range(7)], now=env.now
    )
    tid = add_task(env.db, "Write", estimate_min=60, due_date="2026-11-27")
    block = add_block(env.db, tid, utc(27, 14), utc(27, 15), title="Write", pinned=1)
    before = snapshot(env.db, ["time_blocks", "tasks", "reminders"])
    res = tasks_ops.propose_reschedule(
        env.db,
        tid,
        now=env.now,
        tz=env.tz,
        when={"type": "weekday", "weekday": "monday", "which": "this", "time": "10:00"},
    )
    assert snapshot(env.db, ["time_blocks", "tasks", "reminders"]) == before
    (p,) = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert p.kind == "defer" and p.target_id == tid and p.payload["due_date"] == "2026-11-30"
    proposals.accept(env.db, p.id, now=env.now)
    t = repo.get_task(env.db, tid)
    assert t is not None and (t["due_date"], t["due_time"]) == ("2026-11-30", "10:00")
    assert repo.get_time_block(env.db, block)["status"] == "committed"  # type: ignore[index]


def test_reschedule_without_a_time_proposes_new_blocks_that_replace_the_old_ones_on_accept(env: Env) -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": "08:00", "end": "20:00", "kind": "work"} for d in range(7)], now=env.now
    )
    tid = add_task(env.db, "Write", estimate_min=60)
    block = add_block(env.db, tid, utc(27, 14), utc(27, 15), title="Write")
    before = snapshot(env.db, ["time_blocks"])
    res = tasks_ops.propose_reschedule(env.db, tid, now=env.now, tz=env.tz)
    assert snapshot(env.db, ["time_blocks"]) == before
    (p,) = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert p.kind == "time_block" and p.payload["replaces_block_ids"] == [block]
    assert p.payload["start_utc"] != epoch(utc(27, 14)), "the new slot differs from the one being replaced"
    proposals.accept(env.db, p.id, now=env.now)
    assert repo.get_time_block(env.db, block)["status"] == "cancelled"  # type: ignore[index]
    assert len([r for r in env.rows("time_blocks") if r["status"] == "committed"]) == 1


def test_reschedule_of_a_task_without_blocks_is_refused(env: Env) -> None:
    tid = add_task(env.db, "Write")
    with pytest.raises(tasks_ops.TaskStateError, match="block"):
        tasks_ops.propose_reschedule(env.db, tid, now=env.now, tz=env.tz)


def test_manual_add_is_user_authored_and_audited_as_user(env: Env) -> None:
    tid = tasks_ops.add_task_manually(env.db, "Ring the vet", now=env.now, estimate_min=15, due_date="2026-11-30")
    t = repo.get_task(env.db, tid)
    assert t is not None and t["origin_proposal_id"] is None and t["next_action"] == "Ring the vet"
    (a,) = repo.list_audit_log(env.db, table_name="tasks")
    assert a["actor"] == "user" and a["proposal_id"] is None
    assert proposals.unconfirmed_llm_rows(env.db) == 0
    with pytest.raises(ValueError, match="title"):
        tasks_ops.add_task_manually(env.db, " ", now=env.now)


@pytest.mark.parametrize(
    "bad",
    [{"due_date": d} for d in ("tomorrow", "2027-02-30", "20270131", "2027-W05-1")]
    + [{"estimate_min": m} for m in (-5, 0, 4, 481)],
)
def test_manual_add_refuses_a_bad_date_or_estimate(env: Env, bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"date|Minutes"):
        tasks_ops.add_task_manually(env.db, "Ring the vet", now=env.now, **bad)
    assert env.count("tasks") == 0


def test_mark_unwanted_is_recorded_for_the_replan_gate(env: Env) -> None:
    tid = add_task(env.db, "Archive")
    tasks_ops.mark_unwanted(env.db, tid, now=env.now)
    assert replan.is_unwanted(env.db, tid)
    with pytest.raises(LookupError):
        tasks_ops.mark_unwanted(env.db, 999, now=env.now)
