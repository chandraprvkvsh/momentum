"""Restraint: committed time_blocks and reminders are byte-identical before and after every non-user action."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from svc_helpers import Env, add_block, add_task, epoch, item, parse_reply, snapshot

from momentum.config import Settings
from momentum.daemon.notifiers import CaptureNotifier
from momentum.daemon.tick import tick
from momentum.db import repo
from momentum.planner import replan
from momentum.services import capture, context, export, plan, proposals, reviews, tasks_ops

WATCHED = ["time_blocks", "reminders"]


def setup_committed(env: Env) -> None:
    context.set_availability(
        env.db, [{"weekday": d, "start": "08:00", "end": "20:00", "kind": "work"} for d in range(7)], now=env.now
    )
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Phone the plumber",
                    "phone the plumber at 3pm",
                    when_text="at 3pm",
                    when={"type": "relative_day", "days": 0, "time": "15:00"},
                ),
                item(
                    "reminder",
                    "Water the plants",
                    "water the plants every day at 7am",
                    when_text="at 7am",
                    recurrence={"freq": "daily", "time": "07:00"},
                ),
            ]
        )
    )
    out = env.capture("phone the plumber at 3pm and water the plants every day at 7am")
    for pid in out.proposal_ids:
        env.accept(pid)
    tid = add_task(env.db, "Write the report", estimate_min=60)
    add_block(
        env.db,
        tid,
        datetime(2026, 11, 27, 14, tzinfo=UTC),
        datetime(2026, 11, 27, 15, tzinfo=UTC),
        title="Write the report",
    )
    add_block(
        env.db,
        None,
        datetime(2026, 11, 27, 16, tzinfo=UTC),
        datetime(2026, 11, 27, 17, tzinfo=UTC),
        title="Class",
        kind="fixed",
        pinned=1,
    )
    add_block(
        env.db,
        tid,
        datetime(2026, 11, 20, 9, tzinfo=UTC),
        datetime(2026, 11, 20, 10, tzinfo=UTC),
        title="Earlier",
        status="done",
    )


def test_no_non_user_action_changes_a_committed_block_or_reminder(env: Env, tmp_path: Path) -> None:
    setup_committed(env)
    base = snapshot(env.db, WATCHED)
    assert base["time_blocks"] and base["reminders"]

    def unchanged(label: str) -> None:
        assert snapshot(env.db, WATCHED) == base, f"{label} changed a committed block or reminder"

    # captures of every flavour
    env.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    out = env.capture("ring the vet")
    unchanged("capture")
    env.reply(parse_reply([item("energy_signal", "Worn out", "I'm worn out", energy_level="low", period="this_week")]))
    env.capture("I'm worn out")
    unchanged("energy capture")
    env.capture("I want to kill myself")
    unchanged("crisis capture")
    env.reply({"status": 500}, sticky=True)
    env.capture("ring the vet again")
    unchanged("failed capture")
    env.ctl.reset()
    # chips, rejects, expiry
    p = proposals.get_proposal(env.db, out.proposal_ids[0])
    assert p is not None
    capture.answer_chip(env.db, p.id, "estimate", 30, now=env.now)
    unchanged("answer_chip")
    proposals.reject(env.db, p.id, now=env.now)
    unchanged("reject")
    proposals.expire_batches(env.db, now=env.now + timedelta(days=30))
    unchanged("expire")
    # planning proposals
    plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    unchanged("propose_schedule")
    plan.propose_interruption(env.db, now=env.now, tz=env.tz)
    unchanged("propose_interruption")
    tid = repo.list_tasks(env.db)[0]["id"]
    tasks_ops.propose_reschedule(env.db, tid, now=env.now, tz=env.tz)
    unchanged("propose_reschedule")
    tasks_ops.propose_option(env.db, tid, "shrink", now=env.now, tz=env.tz, mvv="Outline it")
    unchanged("propose_option")
    plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=None)
    unchanged("morning_menu")
    # views, reviews, decompose, export
    plan.today_view(env.db, now=env.now, tz=env.tz)
    plan.week_view(env.db, now=env.now, tz=env.tz)
    unchanged("views")
    env.reply({"summary": "Here is the week in review.", "suggestions": []})
    reviews.weekly_review(env.db, week_start=date(2026, 11, 23), now=env.now, tz=env.tz, llm=env.llm)
    reviews.daily_review(env.db, day=date(2026, 11, 27), now=env.now, tz=env.tz)
    unchanged("reviews")
    export.write_json_export(env.db, tmp_path / "x" / "e.json", now=env.now)
    export.write_markdown_export(env.db, tmp_path / "x" / "e.md", now=env.now)
    unchanged("export")
    # the daemon materialises instances and delivers; it never edits the reminder or block rows
    tick(
        env.db,
        env.clock,
        [CaptureNotifier(tmp_path / "cap.jsonl")],
        Settings(),
        system_zone=lambda: env.tz,
        dnd_probe=lambda: False,
    )
    env.clock.advance(timedelta(hours=6))
    tick(
        env.db,
        env.clock,
        [CaptureNotifier(tmp_path / "cap.jsonl")],
        Settings(),
        system_zone=lambda: env.tz,
        dnd_probe=lambda: False,
    )
    unchanged("daemon tick")


def test_sweep_only_changes_status_never_the_times(env: Env) -> None:
    tid = add_task(env.db, "Write", estimate_min=60)
    past = add_block(
        env.db, tid, datetime(2026, 11, 26, 9, tzinfo=UTC), datetime(2026, 11, 26, 10, tzinfo=UTC), title="Write"
    )
    pinned = add_block(
        env.db,
        tid,
        datetime(2026, 11, 26, 11, tzinfo=UTC),
        datetime(2026, 11, 26, 12, tzinfo=UTC),
        title="Write",
        pinned=1,
    )
    future = add_block(
        env.db, tid, datetime(2026, 11, 28, 9, tzinfo=UTC), datetime(2026, 11, 28, 10, tzinfo=UTC), title="Write"
    )
    before: dict[int, Any] = {r["id"]: dict(r) for r in repo.list_time_blocks(env.db)}
    swept = plan.sweep(env.db, now=env.now, tz=env.tz)
    assert {s.block_id for s in swept} == {past, pinned}
    for row in repo.list_time_blocks(env.db):
        old = before[row["id"]]
        changed = {k for k in row.keys() if row[k] != old[k]}  # noqa: SIM118
        assert changed <= {"status", "updated_utc"}
        if row["id"] == future:
            assert changed == set()
    assert epoch(env.now) == repo.get_time_block(env.db, past)["updated_utc"]  # type: ignore[index]


def test_no_proposal_is_ever_accepted_by_the_services_on_their_own(env: Env, tmp_path: Path) -> None:
    setup_committed(env)
    env.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    env.capture("ring the vet")
    plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    plan.propose_interruption(env.db, now=env.now, tz=env.tz)
    plan.morning_menu(env.db, now=env.now, tz=env.tz, llm=None)
    leftover = [
        p for p in proposals.list_proposals(env.db) if p.status in ("accepted", "edited") and p.origin != "capture"
    ]
    assert leftover == [] and replan.UNWANTED_KEY
