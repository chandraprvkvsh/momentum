"""P12 daemon: the tick CREATES the day's bundle of adjustment proposals and may notify. It never applies a change.

Guards under test: one bundle per local day, 72 h cool-down, 24 h expiry, nudge budget (6 a day), quiet hours, DND,
crisis holds, claim-then-send. Time is always the injected clock, including across DST edges.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dhelpers import T0, Crash, CrashAfterSend, add_recurring_reminder, add_reminder, epoch, make_env
from phelpers import (
    NEW_YORK,
    WATCHED,
    add_block,
    add_task,
    adjustment_rows,
    batch_ids,
    daily_plan_on,
    hold_capture,
    prefill_soft,
    seed_overload,
    set_mode,
    set_quiet,
    snapshot,
    soft_rows,
)

from momentum.daemon import budget, copy, proactive_tick
from momentum.daemon.notifiers import CaptureNotifier
from momentum.db import repo
from momentum.interfaces import DeliveryResult
from momentum.services import context, proactive, proposals

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
LINK = "/#adjustments"


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def lines_of(env: Any, kind: str) -> list[dict[str, Any]]:
    return [x for x in env.lines() if x["kind"] == kind]


# ------------------------------------------------------------------ defaults: in the app only


def test_default_creates_one_bundle_and_sends_nothing(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 0
    assert len(batch_ids(env.db)) == 1 and len(adjustment_rows(env.db)) == 1
    assert env.lines() == [] and env.notes() == []


def test_the_desktop_notification_is_off_by_default_and_so_is_the_daily_plan(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    assert proactive.get_mode(env.db) == "in_app" and proactive.get_daily_plan_notify(env.db) is False
    for _ in range(4):
        env.tick()
        env.advance(HOUR)
    assert env.lines() == [] and soft_rows(env.db) == []


def test_mode_off_creates_nothing(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "off")
    result = env.tick()
    assert result.bundles_created == 0 and adjustment_rows(env.db) == [] and env.lines() == []


# ------------------------------------------------------------------ notify mode


def test_notify_mode_sends_one_soft_notification_that_counts_against_the_budget(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 1
    (line,) = env.lines()
    title, body = copy.bundle_notice(1)
    assert (line["kind"], line["title"], line["body"], line["soft"]) == ("review_prompt", title, body, True)
    assert line["open_path"] == LINK, "clicking opens the Today page proposal list"
    (row,) = soft_rows(env.db)
    assert (row["kind"], row["delivered_ok"], row["channel"], row["local_date"]) == (
        "review_prompt",
        1,
        "capture",
        "2027-01-12",
    )
    assert budget.soft_sent_today(env.db, T0, "UTC") == 1


def test_running_the_tick_twice_creates_one_bundle_and_one_notification(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    env.tick()
    env.tick()  # straight away: the 15 minute check interval
    env.advance(timedelta(seconds=proactive_tick.CHECK_EVERY_S))
    second = env.tick()  # past the interval, so the whole check runs again and the day guard is what stops it
    env.advance(HOUR)
    env.tick()
    assert second.bundles_created == 0 and second.bundles_notified == 0
    assert len(batch_ids(env.db)) == 1 and len(adjustment_rows(env.db)) == 1
    assert len(lines_of(env, "review_prompt")) == 1 and len(soft_rows(env.db)) == 1


def test_the_daemon_only_creates_proposals_it_never_calls_a_model(tmp_path: Path) -> None:
    import inspect

    assert "llm" not in inspect.signature(proactive_tick.run).parameters
    env = make_env(tmp_path)
    seed_overload(env)
    env.tick()
    assert {r["status"] for r in adjustment_rows(env.db)} == {"proposed"}
    assert env.db.execute("SELECT count(*) FROM llm_calls").fetchone()[0] == 0


# ------------------------------------------------------------------ restraint


def test_committed_blocks_and_reminders_are_byte_identical_across_many_ticks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    add_reminder(env.db, "Take meds", "explicit", fire_local="2027-01-12T13:00")
    add_recurring_reminder(env.db, "Water plants", "FREQ=DAILY", "2027-01-12T07:00", "UTC", "fixed_zone", cls="soft")
    set_mode(env, "notify")
    daily_plan_on(env)
    base = snapshot(env.db, WATCHED)
    assert base["time_blocks"] and base["reminders"] and base["tasks"]
    for _ in range(3 * 48):  # three days, 30 minute ticks
        env.tick()
        env.advance(timedelta(minutes=30))
    assert adjustment_rows(env.db), "the test is not vacuous: bundles were made"
    assert snapshot(env.db, WATCHED) == base
    assert proposals.unconfirmed_llm_rows(env.db) == 0
    assert {r["status"] for r in adjustment_rows(env.db)} <= {"proposed", "expired"}


# ------------------------------------------------------------------ the nudge budget (6 a day)


def test_the_seventh_soft_nudge_of_the_day_is_blocked(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    add_task(env.db, "Write the report", estimate_min=60, due_date="2027-01-12")
    set_mode(env, "notify")
    daily_plan_on(env)
    prefill_soft(env, 5)
    env.tick()  # the bundle notice is the 6th soft nudge
    assert [x["kind"] for x in env.lines()] == ["review_prompt"]
    assert budget.soft_sent_today(env.db, T0, "UTC") == 6
    for _ in range(4):
        env.advance(HOUR)
        env.tick()
    assert [x["kind"] for x in env.lines()] == ["review_prompt"], "the daily plan would be the 7th: blocked"
    assert repo.list_notifications(env.db, kind="daily_plan") == []
    assert budget.soft_sent_today(env.db, T0, "UTC") == 6


def test_a_full_budget_blocks_the_notice_but_the_bundle_is_still_made(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    prefill_soft(env, 6)
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 0
    assert env.lines() == [] and len(soft_rows(env.db)) == 6


def test_the_budget_set_in_the_app_is_the_one_the_daemon_uses(tmp_path: Path) -> None:
    env = make_env(tmp_path, nudge_budget=6)
    seed_overload(env)
    set_mode(env, "notify")
    context.set_nudge_budget(env.db, 0, now=T0)
    assert env.tick().bundles_notified == 0 and env.lines() == []
    context.set_nudge_budget(env.db, 1, now=T0)
    env.advance(60)
    assert env.tick().bundles_notified == 1 and len(env.lines()) == 1


def test_explicit_reminders_are_not_held_back_by_the_bundle_notice(tmp_path: Path) -> None:
    env = make_env(tmp_path, nudge_budget=1)
    seed_overload(env)
    set_mode(env, "notify")
    add_reminder(env.db, "Take meds", "explicit", fire_local="2027-01-12T12:00")
    rid = repo.list_reminders(env.db)[0]["id"]
    from dhelpers import add_instance

    add_instance(env.db, rid, T0)
    env.tick()
    kinds = sorted(x["kind"] for x in env.lines())
    assert kinds == ["reminder", "review_prompt"]


# ------------------------------------------------------------------ quiet hours


def test_no_bundle_and_no_notice_in_quiet_hours_until_the_morning(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 1, 12, 22, 0))
    seed_overload(env)
    set_mode(env, "notify")
    assert env.tick().bundles_created == 0
    env.clock.set(utc(2027, 1, 13, 7, 59))
    env.tick()
    assert adjustment_rows(env.db) == [] and env.lines() == []
    env.clock.set(utc(2027, 1, 13, 8, 0))
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 1 and len(env.lines()) == 1


def test_an_existing_bundle_is_not_announced_in_quiet_hours(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    env.tick()  # in-app mode at noon: the bundle exists, nothing was sent
    set_mode(env, "notify")
    env.clock.set(utc(2027, 1, 12, 22, 0))
    env.tick()
    assert env.lines() == []
    env.clock.set(utc(2027, 1, 13, 8, 0))  # 20 hours old: still open, and now allowed
    env.tick()
    assert len(lines_of(env, "review_prompt")) == 1
    env.clock.set(utc(2027, 1, 13, 12, 0))  # 24 hours: expired, never announced again
    env.tick()
    assert len(lines_of(env, "review_prompt")) == 1


def test_an_expired_bundle_is_never_announced(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    env.tick()
    set_mode(env, "notify")
    env.clock.set(T0 + DAY)  # exactly 24 hours
    env.tick()
    assert env.lines() == [] and {r["status"] for r in adjustment_rows(env.db)} == {"expired"}


def test_quiet_hours_set_in_the_app_apply_to_the_bundle_notice(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    set_quiet(env, "11:00", "13:00")
    env.tick()
    assert adjustment_rows(env.db) == [] and env.lines() == []
    set_quiet(env, "03:00", "03:30")
    env.advance(60)
    env.tick()
    assert len(env.lines()) == 1


# ------------------------------------------------------------------ DND


def test_do_not_disturb_holds_the_notice_back_without_losing_it(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    env.dnd = True
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 0
    assert env.lines() == [] and soft_rows(env.db) == []
    env.dnd = False
    env.advance(60)
    assert env.tick().bundles_notified == 1
    (row,) = soft_rows(env.db)
    assert row["dnd_active"] == 0 and len(env.lines()) == 1


def test_unknown_do_not_disturb_state_does_not_block_the_notice(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    env.dnd = None
    assert env.tick().bundles_notified == 1
    assert soft_rows(env.db)[0]["dnd_active"] is None


# ------------------------------------------------------------------ crisis-held captures


def test_no_notice_while_a_crisis_held_capture_is_recent(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    add_task(env.db, "Write the report", estimate_min=60, due_date="2027-01-15")
    set_mode(env, "notify")
    daily_plan_on(env)
    hold_capture(env, T0 - HOUR)
    result = env.tick()
    assert result.bundles_created == 1, "the card in the app is passive"
    for _ in range(5):
        env.advance(HOUR)
        env.tick()
    assert env.lines() == [] and soft_rows(env.db) == []
    env.clock.set(T0 - HOUR + proactive.HOLD_WINDOW_S * timedelta(seconds=1) + timedelta(minutes=1))
    env.tick()
    assert [x["kind"] for x in env.lines()] == ["daily_plan"]


# ------------------------------------------------------------------ claim-then-send


def test_a_crash_between_send_and_record_is_retried_once_after_five_minutes(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    cap = CaptureNotifier(tmp_path / "capture.jsonl")
    env.notifier = CrashAfterSend(cap)  # type: ignore[assignment]
    with pytest.raises(Crash):
        env.tick()
    assert len(cap.read()) == 1 and soft_rows(env.db) == [], "sent but not recorded"
    assert len(adjustment_rows(env.db)) == 1, "the bundle itself was already committed"
    env.notifier = cap
    env.advance(120)
    env.tick()
    assert len(cap.read()) == 1, "the claim is still fresh"
    env.advance(300)
    env.tick()
    assert len(cap.read()) == 2 and len(soft_rows(env.db)) == 1, "at-least-once: one retry, then recorded"
    for _ in range(3):
        env.advance(HOUR)
        env.tick()
    assert len(cap.read()) == 2 and len(soft_rows(env.db)) == 1


class Failing:
    channel = "desktop"

    def __init__(self) -> None:
        self.calls = 0

    def send(self, notification: Any) -> DeliveryResult:
        self.calls += 1
        return DeliveryResult(ok=False, error="no bus")


def test_a_failing_notifier_is_tried_three_times_then_the_notice_goes_to_the_inbox_only(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    bad = Failing()
    env.notifier = bad  # type: ignore[assignment]
    for _ in range(6):
        env.tick()
        env.advance(timedelta(seconds=301))
    assert bad.calls == 3
    rows = soft_rows(env.db)
    assert [(r["channel"], r["delivered_ok"]) for r in rows] == [("desktop", 0), ("desktop", 0), ("inbox_only", 0)]
    assert budget.soft_sent_today(env.db, T0, "UTC") == 0, "failed sends do not use the budget"
    env.notifier = CaptureNotifier(tmp_path / "capture.jsonl")
    env.advance(HOUR)
    env.tick()
    assert env.lines() == [], "gave up: never sent later"


def test_a_failure_then_a_success_records_one_delivery(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    cap = CaptureNotifier(tmp_path / "capture.jsonl")
    env.notifier = Failing()  # type: ignore[assignment]
    env.tick()
    env.notifier = cap
    env.advance(timedelta(seconds=301))
    env.tick()
    assert len(cap.read()) == 1
    assert [(r["delivered_ok"], r["channel"]) for r in soft_rows(env.db)] == [(0, "desktop"), (1, "capture")]


# ------------------------------------------------------------------ expiry and cool-down


def test_a_bundle_expires_after_24_hours_and_the_subject_waits_72_hours(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    env.tick()
    assert len(batch_ids(env.db)) == 1
    env.clock.set(T0 + DAY - timedelta(seconds=1))
    assert env.tick().adjustments_expired == 0
    assert {r["status"] for r in adjustment_rows(env.db)} == {"proposed"}
    env.clock.set(T0 + DAY)
    result = env.tick()
    assert result.adjustments_expired == 1 and result.bundles_created == 0
    assert {r["status"] for r in adjustment_rows(env.db)} == {"expired"}
    env.clock.set(T0 + 3 * DAY - HOUR)
    env.tick()
    assert len(batch_ids(env.db)) == 1, "still cooling down"
    env.clock.set(T0 + 3 * DAY)
    assert env.tick().bundles_created == 1
    assert len(batch_ids(env.db)) == 2 and len(lines_of(env, "review_prompt")) == 2


def test_seven_days_of_overload_are_three_bundles_not_seven(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    for _ in range(7 * 24):
        env.tick()
        env.advance(HOUR)
    per_day: dict[str, set[str]] = {}
    for row in adjustment_rows(env.db):
        day = datetime.fromtimestamp(row["created_utc"], UTC).date().isoformat()
        per_day.setdefault(day, set()).add(row["batch_id"])
    assert all(len(b) == 1 for b in per_day.values())
    assert sorted(per_day) == ["2027-01-12", "2027-01-15", "2027-01-18"]
    assert len(lines_of(env, "review_prompt")) == 3
    assert len(soft_rows(env.db)) == 3


# ------------------------------------------------------------------ DST edges (America/New_York)


def test_spring_forward_day_quiet_hours_end_at_08_00_local(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 3, 14, 11, 59), zone=NEW_YORK)  # 07:59 EDT
    seed_overload(env, start=utc(2027, 3, 12, 14), tz=NEW_YORK)
    set_mode(env, "notify")
    env.tick()
    assert adjustment_rows(env.db) == [] and env.lines() == []
    env.clock.set(utc(2027, 3, 14, 12, 0))  # 08:00 EDT
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 1
    assert soft_rows(env.db)[0]["local_date"] == "2027-03-14"


def test_the_day_before_spring_forward_quiet_ends_an_hour_later_in_utc(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 3, 13, 12, 59), zone=NEW_YORK)  # 07:59 EST
    seed_overload(env, start=utc(2027, 3, 12, 14), tz=NEW_YORK)
    set_mode(env, "notify")
    env.tick()
    assert adjustment_rows(env.db) == []
    env.clock.set(utc(2027, 3, 13, 13, 0))  # 08:00 EST
    assert env.tick().bundles_created == 1


def test_fall_back_day_quiet_hours_end_at_08_00_local(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 11, 7, 12, 59), zone=NEW_YORK)  # 07:59 EST
    seed_overload(env, start=utc(2027, 11, 5, 14), tz=NEW_YORK)
    set_mode(env, "notify")
    env.tick()
    assert adjustment_rows(env.db) == [] and env.lines() == []
    env.clock.set(utc(2027, 11, 7, 13, 0))  # 08:00 EST
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 1
    assert soft_rows(env.db)[0]["local_date"] == "2027-11-07"


def test_the_day_before_fall_back_08_00_local_is_12_00_utc(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 11, 6, 11, 59), zone=NEW_YORK)  # 07:59 EDT
    seed_overload(env, start=utc(2027, 11, 5, 14), tz=NEW_YORK)
    env.tick()
    assert adjustment_rows(env.db) == []
    env.clock.set(utc(2027, 11, 6, 12, 0))  # 08:00 EDT
    assert env.tick().bundles_created == 1


def test_expiry_is_24_absolute_hours_even_when_the_local_clock_jumps(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 3, 14, 1, 0), zone=NEW_YORK)  # 20:00 EST on the 13th
    seed_overload(env, start=utc(2027, 3, 13, 14), tz=NEW_YORK)
    assert env.tick().bundles_created == 1
    env.clock.set(utc(2027, 3, 15, 0, 59, 59))  # 23 h 59 min 59 s later: 20:59 EDT
    env.tick()
    assert {r["status"] for r in adjustment_rows(env.db)} == {"proposed"}
    env.clock.set(utc(2027, 3, 15, 1, 0))  # 24 h: it is 21:00 EDT, a 23 hour local span
    env.tick()
    assert {r["status"] for r in adjustment_rows(env.db)} == {"expired"}


def test_new_york_local_day_in_the_notice_row(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=utc(2027, 1, 12, 15, 0), zone=NEW_YORK)  # 10:00 EST
    seed_overload(env, start=utc(2027, 1, 12, 14), tz=NEW_YORK)
    set_mode(env, "notify")
    env.tick()
    assert soft_rows(env.db)[0]["local_date"] == "2027-01-12"


# ------------------------------------------------------------------ the daily plan notification


def plan_task(env: Any, day: datetime = T0, title: str = "Write the report") -> int:
    tid = add_task(env.db, title, estimate_min=60, due_date=day.date().isoformat())
    add_block(env.db, tid, day.replace(hour=14, minute=0), day.replace(hour=15, minute=0), title=title)
    return tid


def test_the_daily_plan_is_sent_once_a_local_day_and_only_when_turned_on(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    plan_task(env)
    env.tick()
    assert env.lines() == [], "off by default"
    daily_plan_on(env)
    env.advance(timedelta(seconds=proactive_tick.CHECK_EVERY_S))
    assert env.tick().daily_plans_sent == 1
    (line,) = env.lines()
    title, body = copy.daily_plan_notice(1, 60, 300, ["Write the report"])
    assert (line["kind"], line["title"], line["body"], line["soft"]) == ("daily_plan", title, body, True)
    assert line["open_path"] == "/"
    (row,) = repo.list_notifications(env.db, kind="daily_plan")
    assert (row["soft"], row["delivered_ok"], row["local_date"]) == (1, 1, "2027-01-12")
    for _ in range(6):
        env.advance(HOUR)
        env.tick()
    assert len(lines_of(env, "daily_plan")) == 1
    plan_task(env, utc(2027, 1, 13))
    env.clock.set(utc(2027, 1, 13, 7, 59))
    env.tick()
    assert len(lines_of(env, "daily_plan")) == 1, "quiet hours"
    env.clock.set(utc(2027, 1, 13, 8, 0))
    env.tick()
    assert len(lines_of(env, "daily_plan")) == 2
    assert [r["local_date"] for r in repo.list_notifications(env.db, kind="daily_plan")] == ["2027-01-12", "2027-01-13"]


def test_an_empty_day_sends_no_daily_plan(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    daily_plan_on(env)
    for _ in range(4):
        env.tick()
        env.advance(HOUR)
    assert env.lines() == []


def test_the_daily_plan_waits_for_dnd_and_the_budget(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    plan_task(env)
    daily_plan_on(env)
    env.dnd = True
    env.tick()
    assert env.lines() == []
    env.dnd = False
    env.advance(timedelta(seconds=proactive_tick.CHECK_EVERY_S))
    env.tick()
    assert len(env.lines()) == 1
    other = make_env(tmp_path / "second")
    plan_task(other)
    daily_plan_on(other)
    prefill_soft(other, 6)
    other.tick()
    assert other.lines() == []


def test_the_daily_plan_never_shows_scores_or_streaks(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    plan_task(env, title="Streak of 5 days: call Sam")  # the person's own words are shown as they wrote them
    daily_plan_on(env)
    env.tick()
    (line,) = env.lines()
    fixed = [line["title"], line["body"].split("\n")[0]]
    assert all(copy.lint_strict(t) == [] for t in fixed)


# ------------------------------------------------------------------ housekeeping


def test_old_notice_state_is_pruned(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    repo.set_setting(env.db, "daemon_notice:daily_plan:2026-01-01", {"state": "sent"}, epoch(T0) - 30 * 86400)
    repo.set_setting(env.db, "daemon_notice:bundle:old", {"state": "sent"}, epoch(T0) - 30 * 86400)
    seed_overload(env)
    set_mode(env, "notify")
    env.tick()
    keys = [r["key"] for r in env.db.execute("SELECT key FROM settings WHERE key LIKE 'daemon_notice:%'")]
    assert len(keys) == 1 and keys[0].startswith("daemon_notice:bundle:") and "old" not in keys[0]


def test_a_tick_that_fails_inside_the_proactive_step_does_not_stop_reminders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dhelpers import add_instance

    env = make_env(tmp_path)
    rid = add_reminder(env.db, "Take meds", "explicit")
    iid = add_instance(env.db, rid, T0)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("proactive broke")

    monkeypatch.setattr(proactive_tick, "run", boom)
    import momentum.daemon.tick as tick_module

    monkeypatch.setattr(tick_module.proactive_tick, "run", boom)
    env.tick()
    assert env.instance(iid)["status"] == "delivered" and len(env.lines()) == 1
