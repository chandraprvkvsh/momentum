"""P12 services: one bundle of at most three adjustments per local day, built by code from the bottleneck detector
and the focus score. It creates PROPOSALS and nothing else: no committed row changes before an accept."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from svc_helpers import GATED, T0, Env, add_block, add_task, epoch, snapshot

from momentum.daemon import copy as daemon_copy
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm import copy_rules
from momentum.services import context, proactive, proposals

HOUR = 3600
WATCHED = [*GATED, "task_deps", "task_events", "recurrences", "availability", "context_sections"]
ALL = ["proposals", "notifications", "audit_log", "captures", "llm_calls", "reviews", *WATCHED]


def overload(env: Env, days: int = 3, *, start: datetime | None = None, tz: str | None = None) -> list[int]:
    """`days` days, each holding 400 planned minutes against the 300 minute cap. Priorities 1, 2, 3, 3, ..."""
    first = (start or T0).replace(hour=9, minute=0)
    ids: list[int] = []
    for n in range(days):
        tid = add_task(env.db, f"Big job {n}", priority=min(n + 1, 3), estimate_min=100)
        day = first + timedelta(days=n)
        add_block(env.db, tid, day, day + timedelta(minutes=400), title=f"Big job {n}", tz=tz or env.tz)
        ids.append(tid)
    return ids


def risky_goal(env: Env, name: str, *, est: int = 300, target: str = "2026-11-27") -> tuple[int, int]:
    """A goal due today whose open work (with the buffer) does not fit in one day: deadline_risk."""
    with write_tx(env.db):
        gid = repo.insert_goal(env.db, epoch(T0), statement=name, target_date=target)
        pid = repo.insert_project(env.db, epoch(T0), goal_id=gid, title=f"{name} project")
    tid = add_task(env.db, f"{name} work", project_id=pid, estimate_min=est)
    return gid, tid


def bundle_rows(env: Env) -> list[Any]:
    return repo.list_rows(env.db, "proposals", where={"origin": "adjustment"})


def batches(env: Env) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for row in bundle_rows(env):
        out.setdefault(row["batch_id"], []).append(row)
    return out


def run(env: Env, **kw: Any) -> proactive.BundleResult:
    return proactive.create_bundle(env.db, now=env.now, tz=kw.pop("tz", env.tz), **kw)


# ------------------------------------------------------------------ modes and defaults


def test_default_mode_is_in_app_and_the_daily_plan_notification_is_off(env: Env) -> None:
    assert proactive.MODES == ("off", "in_app", "notify")
    assert proactive.get_mode(env.db) == "in_app"
    assert proactive.get_daily_plan_notify(env.db) is False


def test_modes_are_stored_and_validated(env: Env) -> None:
    for mode in proactive.MODES:
        proactive.set_mode(env.db, mode, now=env.now)
        assert proactive.get_mode(env.db) == mode
    for bad in ("", "on", "NOTIFY", "autopilot", None, 1):
        with pytest.raises(ValueError):
            proactive.set_mode(env.db, bad, now=env.now)  # type: ignore[arg-type]
    assert proactive.get_mode(env.db) == "notify"
    proactive.set_daily_plan_notify(env.db, True, now=env.now)
    assert proactive.get_daily_plan_notify(env.db) is True
    with pytest.raises(ValueError):
        proactive.set_daily_plan_notify(env.db, "yes", now=env.now)  # type: ignore[arg-type]


def test_a_stored_garbage_mode_reads_as_the_safe_default(env: Env) -> None:
    repo.set_setting(env.db, proactive.MODE_KEY, "autopilot", epoch(env.now))
    assert proactive.get_mode(env.db) == "in_app"


def test_mode_off_creates_nothing_and_writes_nothing(env: Env) -> None:
    overload(env)
    proactive.set_mode(env.db, "off", now=env.now)
    before = snapshot(env.db, [*ALL, "settings"])
    res = run(env)
    assert (res.status, res.proposal_ids) == ("off", ())
    assert snapshot(env.db, [*ALL, "settings"]) == before


# ------------------------------------------------------------------ what a bundle is


def test_a_bundle_is_at_most_three_proposals_ranked_by_severity(env: Env) -> None:
    overload(env)  # overloaded_days
    risky_goal(env, "Goal A")
    risky_goal(env, "Goal B")
    add_task(env.db, "Write the whole report", estimate_min=480, due_date="2026-11-27")  # deadline_risk (tasks)
    res = run(env)
    assert res.status == "created" and len(res.proposal_ids) == proactive.BUNDLE_MAX == 3
    rows = bundle_rows(env)
    assert len(rows) == 3 and len({r["batch_id"] for r in rows}) == 1
    assert {r["id"] for r in rows} == set(res.proposal_ids)
    codes = [json.loads(r["payload_json"])["code"] for r in rows]
    assert codes == ["deadline_risk"] * 3, "deadline risk outranks the week's load; the lowest-ranked one waits"
    assert all(r["status"] == "proposed" and r["origin"] == "adjustment" for r in rows)


def test_an_overloaded_week_proposes_a_defer_of_the_lowest_focus_item(env: Env) -> None:
    ids = overload(env)
    res = run(env)
    assert res.status == "created" and len(res.proposal_ids) == 1
    row = repo.get_row(env.db, "proposals", res.proposal_ids[0])
    assert row is not None and row["kind"] == "defer" and row["target_id"] == ids[2], "the lowest-priority item"
    payload = json.loads(row["payload_json"])
    assert payload["subject"] == "overloaded_days:plan" and payload["code"] == "overloaded_days"
    assert payload["due_date"] == "2026-11-30", "the first day with room"
    assert payload["questions"] == [] and payload["why"]
    assert copy_rules.lint(payload["why"]) == [] and daemon_copy.lint_strict(payload["why"]) == []


def test_a_deadline_risk_proposes_a_shrink_of_the_largest_item_in_a_goal(env: Env) -> None:
    gid, big = risky_goal(env, "Learn to swim")
    with write_tx(env.db):
        pid = env.db.execute("SELECT id FROM projects").fetchone()[0]
    add_task(env.db, "Small one", project_id=pid, estimate_min=20)
    res = run(env)
    row = repo.get_row(env.db, "proposals", res.proposal_ids[0])
    assert row is not None and row["kind"] == "shrink" and row["target_id"] == big
    payload = json.loads(row["payload_json"])
    assert payload["subject"] == f"deadline_risk:goal:{gid}" and payload["mvv"] == copy_rules.TEMPLATES["mvv"]


def test_nothing_to_adjust_creates_nothing_and_writes_nothing(env: Env) -> None:
    add_task(env.db, "Ring the vet")
    before = snapshot(env.db, [*ALL, "settings"])
    res = run(env)
    assert (res.status, res.proposal_ids, res.batch_id) == ("nothing", (), None)
    assert snapshot(env.db, [*ALL, "settings"]) == before


def test_no_committed_row_changes_without_an_accept(env: Env) -> None:
    """The restraint snapshot: every gated table is byte-identical before and after the whole proactive path."""
    overload(env)
    risky_goal(env, "Goal A")
    context.set_availability(
        env.db, [{"weekday": d, "start": "08:00", "end": "20:00", "kind": "work"} for d in range(7)], now=env.now
    )
    base = snapshot(env.db, WATCHED)
    assert base["time_blocks"] and base["tasks"] and base["goals"]
    res = run(env)
    assert res.status == "created"
    proactive.open_bundle(env.db, now=env.now)
    proactive.expire_stale(env.db, now=env.now + timedelta(days=5))
    assert snapshot(env.db, WATCHED) == base
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def test_accepting_a_proposal_changes_only_what_it_says(env: Env) -> None:
    ids = overload(env)
    res = run(env)
    base_blocks = snapshot(env.db, ["time_blocks", "goals", "projects", "reminders"])
    out = env.accept(res.proposal_ids[0])
    assert out.status == "accepted"
    task = repo.get_task(env.db, ids[2])
    assert task is not None and task["due_date"] == "2026-11-30"
    assert snapshot(env.db, ["time_blocks", "goals", "projects", "reminders"]) == base_blocks
    audit = repo.list_audit_log(env.db)
    assert [a["actor"] for a in audit] == ["user_confirmed_proposal"]


def test_the_service_never_calls_a_model(env: Env) -> None:
    overload(env)
    assert "llm" not in inspect.signature(proactive.create_bundle).parameters
    run(env)
    proactive.open_bundle(env.db, now=env.now)
    assert env.all_chat_requests() == []


def test_a_target_that_already_has_an_open_proposal_is_not_proposed_again(env: Env) -> None:
    _, big = risky_goal(env, "Goal A")
    with write_tx(env.db):
        proposals.create_proposal(
            env.db,
            epoch(env.now),
            batch_id="manual",
            origin="review",
            kind="shrink",
            payload={"task_id": big, "title": "x", "mvv": "y", "questions": []},
            target_id=big,
        )
    res = run(env)
    assert res.status == "nothing" and res.skipped


# ------------------------------------------------------------------ once a day


def test_running_it_twice_creates_one_bundle(env: Env) -> None:
    overload(env)
    first, second = run(env), run(env)
    assert first.status == "created" and second.status == "already_today"
    assert second.proposal_ids == () and len(batches(env)) == 1 and len(bundle_rows(env)) == 1


def test_an_open_bundle_blocks_a_new_one_even_on_a_new_local_day(env: Env) -> None:
    overload(env, days=14)
    assert run(env).status == "created"
    env.clock.advance(timedelta(hours=23))  # 09:00 the next morning: a new local day, the first bundle still open
    risky_goal(env, "Goal A", target="2026-11-28")
    assert proactive.create_bundle(env.db, now=env.now, tz=env.tz).status == "open_bundle"
    env.clock.advance(timedelta(hours=1))
    proactive.expire_stale(env.db, now=env.now)
    assert proactive.create_bundle(env.db, now=env.now, tz=env.tz).status in ("created", "nothing")


def test_seven_days_of_overload_make_at_most_one_bundle_a_day_not_seven_cards(env: Env) -> None:
    """s42: the same overload every day. Expiry after 24 h and the 72 h cool-down keep it to days 0, 3 and 6."""
    overload(env, days=14)
    created: list[datetime] = []
    for _ in range(7):
        proactive.expire_stale(env.db, now=env.now)
        if run(env).status == "created":
            created.append(env.now)
        env.clock.advance(timedelta(days=1))
    assert [d - T0 for d in created] == [timedelta(0), timedelta(days=3), timedelta(days=6)]
    per_day: dict[str, set[str]] = {}
    for row in bundle_rows(env):
        day = datetime.fromtimestamp(row["created_utc"], UTC).date().isoformat()
        per_day.setdefault(day, set()).add(row["batch_id"])
    assert all(len(b) == 1 for b in per_day.values())
    assert len(bundle_rows(env)) == 3
    assert {r["status"] for r in bundle_rows(env)} == {"expired", "proposed"}


def test_the_local_day_is_the_users_not_utc_and_not_24_hours(env: Env) -> None:
    """New York falls back on 2027-11-07, a 25 hour day: 24 hours after the first bundle it is still the same day."""
    tz = "America/New_York"
    context.set_quiet_hours(env.db, "03:00", "03:30", now=env.now)
    first = datetime(2027, 11, 7, 4, 30, tzinfo=UTC)  # 00:30 EDT
    overload(env, days=14, start=datetime(2027, 11, 6, 14, tzinfo=UTC), tz=tz)
    assert proactive.create_bundle(env.db, now=first, tz=tz).status == "created"
    for row in bundle_rows(env):
        repo.decide_proposal(env.db, row["id"], "rejected", epoch(first))
    same_day = datetime(2027, 11, 8, 4, 30, tzinfo=UTC)  # 23:30 EST, 24 h later, still 7 November
    assert proactive.create_bundle(env.db, now=same_day, tz=tz).status == "already_today"
    next_day = datetime(2027, 11, 8, 5, 30, tzinfo=UTC)  # 00:30 EST on 8 November
    assert proactive.create_bundle(env.db, now=next_day, tz=tz).status == "nothing", "a new day, but cooled down"


def test_bundle_quiet_hours_follow_the_zone_across_the_dst_edges(env: Env) -> None:
    tz = "America/New_York"
    overload(env, days=14, start=datetime(2027, 3, 12, 14, tzinfo=UTC), tz=tz)
    # spring forward on 14 March: 08:00 is 13:00Z on the 13th (EST) and 12:00Z on the 14th (EDT)
    assert proactive.create_bundle(env.db, now=datetime(2027, 3, 13, 12, 59, tzinfo=UTC), tz=tz).status == "quiet"
    assert proactive.create_bundle(env.db, now=datetime(2027, 3, 14, 11, 59, tzinfo=UTC), tz=tz).status == "quiet"
    assert proactive.create_bundle(env.db, now=datetime(2027, 3, 14, 12, 0, tzinfo=UTC), tz=tz).status == "created"
    assert env.count("proposals") == 1


def test_bundle_quiet_hours_on_the_fall_back_day(env: Env) -> None:
    tz = "America/New_York"
    overload(env, days=14, start=datetime(2027, 11, 5, 14, tzinfo=UTC), tz=tz)
    # fall back on 7 November: 08:00 is 12:00Z on the 6th (EDT) and 13:00Z on the 7th (EST)
    assert proactive.create_bundle(env.db, now=datetime(2027, 11, 7, 12, 59, tzinfo=UTC), tz=tz).status == "quiet"
    assert proactive.create_bundle(env.db, now=datetime(2027, 11, 7, 13, 0, tzinfo=UTC), tz=tz).status == "created"


def test_a_bundle_waits_for_waking_hours(env: Env) -> None:
    overload(env, days=14)
    env.clock.set(datetime(2026, 11, 27, 22, 0, tzinfo=UTC))  # London in November: UTC+0, quiet from 21:30
    before = snapshot(env.db, ["proposals"])
    assert run(env).status == "quiet"
    assert snapshot(env.db, ["proposals"]) == before
    env.clock.set(datetime(2026, 11, 28, 8, 0, tzinfo=UTC))
    assert run(env).status == "created"


def test_the_quiet_hours_the_owner_set_in_the_app_apply(env: Env) -> None:
    overload(env)
    context.set_quiet_hours(env.db, "09:00", "11:00", now=env.now)
    assert run(env).status == "quiet"


# ------------------------------------------------------------------ cool-down per subject


def test_a_subject_cools_down_for_72_hours_even_after_a_reject(env: Env) -> None:
    overload(env, days=14)
    assert run(env).status == "created"
    for row in bundle_rows(env):
        repo.decide_proposal(env.db, row["id"], "rejected", epoch(env.now))
    assert proactive.COOLDOWN_S == 72 * HOUR
    just_before = T0 + timedelta(hours=72) - timedelta(seconds=1)
    assert proactive.create_bundle(env.db, now=just_before, tz=env.tz).status == "nothing"
    assert proactive.cooled_subjects(env.db, now=just_before) == {"overloaded_days:plan"}
    assert proactive.create_bundle(env.db, now=T0 + timedelta(hours=72), tz=env.tz).status == "created"
    assert proactive.cooled_subjects(env.db, now=T0 + timedelta(hours=72)) == {"overloaded_days:plan"}


def test_only_the_cooled_subject_is_left_out(env: Env) -> None:
    overload(env, days=14)
    assert run(env).status == "created"
    env.clock.advance(timedelta(days=1))
    proactive.expire_stale(env.db, now=env.now)
    risky_goal(env, "Goal A", target="2026-11-28")
    res = run(env)
    assert res.status == "created" and len(res.proposal_ids) == 1
    payload = json.loads(repo.get_row(env.db, "proposals", res.proposal_ids[0])["payload_json"])  # type: ignore[index]
    assert payload["code"] == "deadline_risk" and "overloaded_days:plan" in res.skipped_subjects


# ------------------------------------------------------------------ expiry


def test_open_proposals_expire_after_24_hours_and_decided_ones_are_untouched(env: Env) -> None:
    overload(env)
    risky_goal(env, "Goal A")
    res = run(env)
    first, second = res.proposal_ids
    env.accept(first)
    assert proactive.EXPIRY_S == 24 * HOUR
    assert proactive.expire_stale(env.db, now=env.now + timedelta(hours=24, seconds=-1)) == 0
    assert proactive.expire_stale(env.db, now=env.now + timedelta(hours=24)) == 1
    states = {r["id"]: r["status"] for r in bundle_rows(env)}
    assert states == {first: "accepted", second: "expired"}
    assert proactive.expire_stale(env.db, now=env.now + timedelta(days=9)) == 0


def test_expiry_leaves_other_origins_alone(env: Env) -> None:
    with write_tx(env.db):
        proposals.create_proposal(
            env.db, epoch(env.now), batch_id="x", origin="review", kind="shrink", payload={"questions": []}
        )
    assert proactive.expire_stale(env.db, now=env.now + timedelta(days=9)) == 0
    assert repo.list_rows(env.db, "proposals")[0]["status"] == "proposed"


def test_the_open_bundle_hides_a_stale_one_even_before_it_is_expired(env: Env) -> None:
    overload(env)
    res = run(env)
    assert [p.id for p in proactive.open_bundle(env.db, now=env.now)] == list(res.proposal_ids)
    assert proactive.open_bundle(env.db, now=env.now + timedelta(hours=23)) != []
    assert proactive.open_bundle(env.db, now=env.now + timedelta(hours=24)) == []
    env.accept(res.proposal_ids[0])
    assert proactive.open_bundle(env.db, now=env.now) == []


# ------------------------------------------------------------------ s40 and s41


def test_s40_a_new_meeting_pushes_a_day_over_the_cap_and_one_bundle_proposes_a_defer(env: Env) -> None:
    ids = overload(env, days=2)
    assert run(env).status == "nothing", "two heavy days are not a pattern yet"
    third = T0.replace(hour=9) + timedelta(days=2)
    with write_tx(env.db):
        pid = proposals.create_proposal(
            env.db,
            epoch(env.now),
            batch_id="meeting",
            origin="schedule",
            kind="time_block",
            payload={
                "task_id": ids[1],
                "title": "Workshop",
                "kind": "task",
                "time_mode": "floating",
                "tz": env.tz,
                "start_utc": epoch(third),
                "end_utc": epoch(third + timedelta(minutes=400)),
                "start_local": third.strftime("%Y-%m-%dT%H:%M"),
                "end_local": (third + timedelta(minutes=400)).strftime("%Y-%m-%dT%H:%M"),
                "questions": [],
            },
        )
    env.accept(pid)
    base = snapshot(env.db, WATCHED)
    res = run(env)
    assert res.status == "created"
    assert [r["kind"] for r in bundle_rows(env)] == ["defer"]
    assert snapshot(env.db, WATCHED) == base, "nothing moved before an accept"


def test_s41_a_slip_makes_a_due_date_infeasible_and_a_shrink_is_proposed(env: Env) -> None:
    tid = add_task(env.db, "Hand in the form", estimate_min=240, due_date="2026-11-28")
    assert run(env).status == "nothing", "240 min with buffer fits in two days"
    env.clock.advance(timedelta(days=1))  # the day passes without it being done: due today, 312 min needed, 300 room
    base = snapshot(env.db, WATCHED)
    res = run(env)
    assert res.status == "created"
    row = bundle_rows(env)[0]
    assert row["kind"] == "shrink" and row["target_id"] == tid
    assert snapshot(env.db, WATCHED) == base


# ------------------------------------------------------------------ crisis-held captures


def test_a_crisis_held_capture_marks_a_hold_window(env: Env) -> None:
    assert proactive.crisis_hold_active(env.db, now=env.now) is False
    out = env.capture("I want to kill myself")
    assert out.status == "safety_hold"
    assert env.count("proposals") == 0, "a held capture makes no proposal and keeps no text"
    assert proactive.HOLD_WINDOW_S == 72 * HOUR
    assert proactive.crisis_hold_active(env.db, now=env.now) is True
    assert proactive.crisis_hold_active(env.db, now=env.now + timedelta(hours=72, seconds=-1)) is True
    assert proactive.crisis_hold_active(env.db, now=env.now + timedelta(hours=72)) is False
    assert env.all_chat_requests() == []


def test_an_ordinary_failed_capture_is_not_a_crisis_hold(env: Env) -> None:
    repo.insert_capture(
        env.db, epoch(env.now), source="text", raw_text="x", tz=env.tz, status="failed", error="timeout"
    )
    assert proactive.crisis_hold_active(env.db, now=env.now) is False


# ------------------------------------------------------------------ the daily plan facts


def test_daily_plan_facts_are_counts_and_titles_only(env: Env) -> None:
    assert proactive.daily_plan_facts(env.db, now=env.now, tz=env.tz) is None, "nothing planned: nothing to send"
    tid = add_task(env.db, "Write the report <b>now</b>", estimate_min=60, due_date="2026-11-27")
    add_block(env.db, tid, T0.replace(hour=14), T0.replace(hour=15), title="Write the report <b>now</b>", tz=env.tz)
    facts = proactive.daily_plan_facts(env.db, now=env.now, tz=env.tz)
    assert facts is not None
    assert facts.count == 1 and facts.load_min == 60 and facts.cap_min == 300
    assert facts.titles == ("Write the report b now /b",), "angle brackets are removed from user words"
