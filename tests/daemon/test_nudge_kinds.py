"""The weekly-review and past-date nudges: off by default, one switch each, and the same budget, quiet hours, gap,
Do Not Disturb, snooze and 72 hour crisis hold as every other soft nudge. Nothing is ever changed by them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dhelpers import T0, Env, epoch, make_env
from phelpers import add_task, hold_capture, prefill_soft, set_quiet, soft_rows

from momentum.daemon import copy, prefs, proactive_tick
from momentum.db import repo
from momentum.services import proactive

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
SUNDAY_NOON = datetime(2027, 1, 17, 12, 0, tzinfo=UTC)
SUNDAY_NIGHT = datetime(2027, 1, 17, 23, 0, tzinfo=UTC)  # inside the default quiet hours


def switch(env: Env, **groups: bool) -> None:
    chosen = {gid: False for gid, *_ in prefs.GROUPS}
    chosen.update(groups)
    prefs.save_switches(env.db, master=True, groups=chosen, now_s=epoch(env.clock.now_utc()))


def lines_of(env: Env, kind: str) -> list[dict[str, Any]]:
    return [x for x in env.lines() if x["kind"] == kind]


def past_task(env: Env, title: str = "File the form", due: str = "2027-01-10") -> int:
    return add_task(env.db, title, due_date=due)


def sunday_env(tmp_path: Path) -> Env:
    env = make_env(tmp_path, start=SUNDAY_NOON)
    add_task(env.db, "Write the report")  # something to look back on
    return env


# ------------------------------------------------------------------ defaults and switches


def test_both_new_switches_exist_and_are_off_by_default(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    loaded = prefs.load(env.db)
    assert not loaded.group_on("weekly_review") and not loaded.group_on("overdue")
    assert loaded.group_on("reminders") and loaded.group_on("plan_checkins"), "the old defaults are unchanged"
    assert prefs.muted(loaded, "weekly_review") and prefs.muted(loaded, "overdue")
    assert prefs.NotifyPrefs().group_on("overdue") is False and prefs.NotifyPrefs().group_on("reminders") is True


def test_nothing_is_sent_by_default(tmp_path: Path) -> None:
    env = sunday_env(tmp_path)
    past_task(env)
    for _ in range(4):
        env.tick()
        env.advance(HOUR)
    assert env.lines() == [] and soft_rows(env.db) == []


def test_a_switch_saved_on_is_read_back_and_a_save_without_it_turns_it_off(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    switch(env, overdue=True)
    assert prefs.load(env.db).group_on("overdue") and not prefs.load(env.db).group_on("weekly_review")
    switch(env)
    assert not prefs.load(env.db).group_on("overdue")


# ------------------------------------------------------------------ past-date nudge


def test_past_date_nudge_names_the_items_in_calm_words_and_sends_nothing_else(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env, "File the form", "2027-01-10")
    past_task(env, "Call the bank", "2027-01-11")
    due_today = add_task(env.db, "Due today", due_date="2027-01-12")
    add_task(env.db, "Done long ago", due_date="2027-01-01", status="done")
    add_task(env.db, "Dropped", due_date="2027-01-01", status="dropped")
    add_task(env.db, "Someday", due_date="2027-01-01", status="someday")
    switch(env, overdue=True)
    env.tick()
    (line,) = env.lines()
    title, body = copy.past_date_notice(2, ["File the form", "Call the bank"])
    assert (line["kind"], line["title"], line["body"], line["soft"]) == ("digest", title, body, True)
    assert "Due today" not in line["body"] and "Done long ago" not in line["body"]
    assert copy.lint_strict(line["title"] + line["body"]) == []
    assert "overdue" not in (line["title"] + line["body"]).lower()
    (row,) = soft_rows(env.db)
    assert (row["delivered_ok"], row["local_date"]) == (1, "2027-01-12")
    assert repo.get_task(env.db, due_today)["due_date"] == "2027-01-12", "nothing was moved"


def test_past_date_nudge_does_not_move_or_change_any_task(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    tid = past_task(env)
    before = tuple(repo.get_task(env.db, tid))
    switch(env, overdue=True)
    env.tick()
    assert len(env.lines()) == 1
    assert tuple(repo.get_task(env.db, tid)) == before


def test_no_past_date_items_means_no_nudge(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    add_task(env.db, "Later", due_date="2027-02-01")
    switch(env, overdue=True)
    env.tick()
    assert env.lines() == []


def test_past_date_nudge_is_sent_once_then_waits_72_hours(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, overdue=True)
    for _ in range(8):
        env.tick()
        env.advance(HOUR)
    assert len(env.lines()) == 1
    env.clock.set(T0 + timedelta(hours=71))
    env.tick()
    assert len(env.lines()) == 1, "still inside the 72 hours"
    env.clock.set(T0 + timedelta(hours=73))
    env.tick()
    assert len(env.lines()) == 2


def test_past_date_nudge_budget_blocks_it_and_it_goes_out_when_room_returns(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, overdue=True)
    prefill_soft(env, env.settings.nudge_budget)  # today's soft budget is used up
    env.tick()
    assert env.lines() == []
    env.clock.set(T0 + DAY)  # the next local day
    env.tick()
    assert len(env.lines()) == 1


def test_past_date_nudge_waits_out_quiet_hours(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=datetime(2027, 1, 12, 23, 0, tzinfo=UTC))
    past_task(env)
    switch(env, overdue=True)
    env.tick()
    assert env.lines() == []
    env.clock.set(datetime(2027, 1, 13, 8, 0, tzinfo=UTC))
    env.tick()
    assert len(env.lines()) == 1


def test_past_date_nudge_follows_quiet_hours_set_in_the_app(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, overdue=True)
    set_quiet(env, "11:00", "13:00")
    env.tick()
    assert env.lines() == []
    env.advance(2 * 3600)
    env.tick()
    assert len(env.lines()) == 1


def test_past_date_nudge_respects_dnd_snooze_gap_and_master(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, overdue=True)
    env.dnd = True
    env.tick()
    assert env.lines() == []
    env.dnd = False
    prefs.set_snooze(env.db, 15, now_s=epoch(env.clock.now_utc()))
    env.tick()
    assert env.lines() == []
    env.advance(16 * 60)
    prefs.save_gap(env.db, 30, now_s=epoch(env.clock.now_utc()))
    prefill_soft(env, 1)
    env.db.execute("UPDATE notifications SET created_utc=?", (epoch(env.clock.now_utc()) - 60,))
    env.tick()
    assert env.lines() == [], "the minimum gap since the last soft nudge"
    env.advance(31 * 60)
    prefs.save_switches(env.db, master=False, groups={"overdue": True}, now_s=epoch(env.clock.now_utc()))
    env.tick()
    assert env.lines() == [], "master switch off"
    prefs.save_switches(env.db, master=True, groups={"overdue": True}, now_s=epoch(env.clock.now_utc()))
    env.tick()
    assert len(env.lines()) == 1


def test_past_date_nudge_is_held_back_by_a_recent_crisis_capture_for_72_hours(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, overdue=True)
    hold_capture(env, T0 - HOUR)
    for _ in range(6):
        env.tick()
        env.advance(HOUR)
    assert env.lines() == []
    env.clock.set(T0 - HOUR + timedelta(seconds=proactive.HOLD_WINDOW_S + 60))
    env.tick()
    assert len(env.lines()) == 1


def test_past_date_nudge_switch_off_sends_nothing_even_with_the_other_on(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    past_task(env)
    switch(env, weekly_review=True)
    env.tick()
    assert lines_of(env, "digest") == []


# ------------------------------------------------------------------ weekly review nudge


def test_weekly_review_nudge_goes_out_on_sunday_once(tmp_path: Path) -> None:
    env = sunday_env(tmp_path)
    switch(env, weekly_review=True)
    env.tick()
    (line,) = env.lines()
    title, body = copy.weekly_review_notice()
    assert (line["kind"], line["title"], line["body"], line["soft"]) == ("review_prompt", title, body, True)
    assert line["open_path"] == proactive_tick.REVIEW_LINK
    assert copy.lint_strict(title + body) == []
    for _ in range(10):
        env.advance(HOUR / 2)
        env.tick()
    assert len(env.lines()) == 1
    (row,) = soft_rows(env.db)
    assert (row["kind"], row["local_date"]) == ("review_prompt", "2027-01-17")


def test_weekly_review_nudge_is_not_sent_on_other_days(tmp_path: Path) -> None:
    env = make_env(tmp_path)  # a Tuesday
    add_task(env.db, "Write the report")
    switch(env, weekly_review=True)
    for _ in range(6):
        env.tick()
        env.advance(DAY)
        if env.clock.now_utc().weekday() == 6:
            break
    assert env.lines() == []


def test_weekly_review_nudge_next_week_is_a_new_notice(tmp_path: Path) -> None:
    env = sunday_env(tmp_path)
    switch(env, weekly_review=True)
    env.tick()
    env.clock.set(SUNDAY_NOON + 7 * DAY)
    env.tick()
    assert len(env.lines()) == 2


def test_weekly_review_nudge_skips_a_week_already_reviewed(tmp_path: Path) -> None:
    env = sunday_env(tmp_path)
    repo.insert_review(
        env.db, epoch(SUNDAY_NOON), type="weekly", period_start="2027-01-11", period_end="2027-01-17",
        facts_json="{}", status="done",
    )  # fmt: skip
    switch(env, weekly_review=True)
    env.tick()
    assert env.lines() == []


def test_weekly_review_nudge_needs_something_to_look_back_on(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=SUNDAY_NOON)
    switch(env, weekly_review=True)
    env.tick()
    assert env.lines() == []


def test_weekly_review_nudge_waits_out_quiet_hours_and_is_lost_after_sunday(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=SUNDAY_NIGHT)
    add_task(env.db, "Write the report")
    switch(env, weekly_review=True)
    env.tick()
    assert env.lines() == [], "quiet hours"
    env.clock.set(datetime(2027, 1, 18, 8, 0, tzinfo=UTC))  # Monday morning
    env.tick()
    assert env.lines() == [], "Sunday is over; the next one is a week away"


def test_weekly_review_nudge_respects_budget_dnd_switch_and_crisis_hold(tmp_path: Path) -> None:
    env = sunday_env(tmp_path)
    switch(env, weekly_review=True)
    prefill_soft(env, env.settings.nudge_budget, local_date="2027-01-17")
    env.tick()
    assert env.lines() == [], "budget"
    env.db.execute("DELETE FROM notifications")
    env.dnd = True
    env.tick()
    assert env.lines() == [], "Do Not Disturb"
    env.dnd = False
    hold_capture(env, SUNDAY_NOON - HOUR)
    env.tick()
    assert env.lines() == [], "crisis hold"
    env.db.execute("DELETE FROM captures")
    switch(env)
    env.tick()
    assert env.lines() == [], "switch off"
    switch(env, weekly_review=True)
    env.tick()
    assert len(env.lines()) == 1


def test_weekly_review_nudge_uses_the_local_day_not_the_utc_day(tmp_path: Path) -> None:
    # Sunday 23:30 UTC is already Monday 09:30 in Sydney: no nudge; Sunday 12:00 UTC is Sunday 23:00 there (quiet).
    # Saturday 23:30 UTC is Sunday 10:30 in Sydney: nudge.
    env = make_env(tmp_path, start=datetime(2027, 1, 16, 23, 30, tzinfo=UTC), zone="Australia/Sydney")
    add_task(env.db, "Write the report")
    switch(env, weekly_review=True)
    env.tick()
    assert len(env.lines()) == 1
    (row,) = soft_rows(env.db)
    assert row["local_date"] == "2027-01-17"
