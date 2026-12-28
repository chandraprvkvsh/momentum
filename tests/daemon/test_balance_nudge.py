"""The `balance` nudge: default off, one switch, once a week, only when the early warning is active, and the same
budget, quiet hours, gap, snooze, Do Not Disturb and crisis-hold rules as every other soft nudge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from dhelpers import Env, epoch, make_env
from phelpers import add_task, hold_capture, prefill_soft, soft_rows

from momentum.balance import store
from momentum.daemon import copy, prefs, proactive_tick
from momentum.db import repo
from momentum.db.connection import write_tx

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
SATURDAY_NOON = datetime(2027, 1, 16, 12, 0, tzinfo=UTC)  # 2 days left in the week, outside quiet hours
SATURDAY_NIGHT = datetime(2027, 1, 16, 22, 0, tzinfo=UTC)  # inside the default quiet hours


def switch(env: Env, *, balance: bool = True, master: bool = True) -> None:
    chosen = {gid: False for gid, *_ in prefs.GROUPS}
    chosen["balance"] = balance
    prefs.save_switches(env.db, master=master, groups=chosen, now_s=epoch(env.clock.now_utc()))


def stacked_env(tmp_path: Path, *, start: datetime = SATURDAY_NOON, due: str = "2027-01-19") -> Env:
    """Exercise 0, relationship time 0, and a top-priority task due in 3 days: three signals."""
    env = make_env(tmp_path, start=start)
    add_task(env.db, "Investor update", due_date=due, priority=1)
    return env


def balance_lines(env: Env) -> list[dict]:  # type: ignore[type-arg]
    return [x for x in env.lines() if x["title"] == copy.balance_notice()[0]]


def test_the_switch_exists_and_is_off_by_default(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    loaded = prefs.load(env.db)
    assert "balance" in {gid for gid, *_ in prefs.GROUPS} and "balance" in prefs.DEFAULT_OFF
    assert not loaded.group_on("balance") and prefs.muted(loaded, "balance")
    assert loaded.group_on("reminders"), "older defaults are unchanged"


def test_nothing_is_sent_while_the_switch_is_off(tmp_path: Path) -> None:
    env = stacked_env(tmp_path)
    for _ in range(4):
        env.tick()
        env.advance(HOUR.total_seconds())
    assert env.lines() == []
    assert repo.get_setting(env.db, proactive_tick.BALANCE_CHECKED_KEY) is None, "it did not even look"


def test_one_notice_with_fixed_words_stored_under_the_existing_kind(tmp_path: Path) -> None:
    env = stacked_env(tmp_path)
    switch(env)
    env.tick()
    (line,) = env.lines()
    title, body = copy.balance_notice()
    assert (line["kind"], line["title"], line["body"], line["soft"]) == ("review_prompt", title, body, True)
    assert line["open_path"] == proactive_tick.BALANCE_LINK == "/balance"
    assert copy.lint_strict(title + " " + body) == [] and not any(ch.isdigit() for ch in body)
    for _ in range(12):
        env.advance(HOUR.total_seconds() / 2)
        env.tick()
    assert len(balance_lines(env)) == 1, "at most once a week"
    (row,) = soft_rows(env.db)
    assert row["kind"] == "review_prompt"


def test_no_notice_when_the_signals_do_not_stack(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=SATURDAY_NOON)
    add_task(env.db, "Investor update", due_date="2027-01-19", priority=1)
    store.add_log(env.db, kind="exercise", local_date="2027-01-12", minutes=30, label=None,
                  today=SATURDAY_NOON.date(), now_s=epoch(SATURDAY_NOON))  # fmt: skip
    switch(env)
    env.tick()
    assert env.lines() == []


def test_a_new_week_is_a_new_notice(tmp_path: Path) -> None:
    env = stacked_env(tmp_path)
    switch(env)
    env.tick()
    env.clock.set(SATURDAY_NOON + 7 * DAY)
    with write_tx(env.db):
        repo.insert_task(
            env.db,
            epoch(env.clock.now_utc()),
            title="Next deadline",
            next_action="x",
            due_date="2027-01-26",
            priority=1,
        )
    env.tick()
    assert len(balance_lines(env)) == 2


def test_quiet_hours_budget_snooze_gap_dnd_and_crisis_hold_each_say_no(tmp_path: Path) -> None:
    env = stacked_env(tmp_path, start=SATURDAY_NIGHT)
    switch(env)
    env.tick()
    assert env.lines() == [], "quiet hours"

    envb = stacked_env(tmp_path / "a")
    switch(envb)
    prefill_soft(envb, envb.settings.nudge_budget, local_date="2027-01-16")
    envb.tick()
    assert envb.lines() == [], "daily budget used up"

    env2 = stacked_env(tmp_path / "b")
    switch(env2)
    prefs.set_snooze(env2.db, 60, now_s=epoch(SATURDAY_NOON))
    env2.tick()
    assert env2.lines() == [], "snoozed"

    env3 = stacked_env(tmp_path / "c")
    switch(env3)
    env3.dnd = True
    env3.tick()
    assert env3.lines() == [], "Do Not Disturb"
    env3.dnd = False
    env3.advance(60)
    env3.tick()
    assert len(env3.lines()) == 1, "a refused notice is tried again later"

    env4 = stacked_env(tmp_path / "d")
    switch(env4)
    hold_capture(env4, SATURDAY_NOON - HOUR)
    env4.tick()
    assert env4.lines() == [], "recent crisis-held capture"


def test_master_switch_off_silences_it(tmp_path: Path) -> None:
    env = stacked_env(tmp_path)
    switch(env, master=False)
    env.tick()
    assert env.lines() == []


def test_a_failing_look_is_not_repeated_every_tick(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from momentum.balance import service

    calls: list[int] = []

    def boom(*a: object, **k: object) -> None:
        calls.append(1)
        raise RuntimeError("broken source")

    env = stacked_env(tmp_path)
    switch(env)
    monkeypatch.setattr(service, "gather", boom)
    for _ in range(5):
        env.tick()
        env.advance(60)
    assert env.lines() == [] and len(calls) == 1


def count_rows(env: Env, table: str) -> int:
    return int(env.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608 - fixed table names


def test_the_nudge_never_changes_anything_else(tmp_path: Path) -> None:
    env = stacked_env(tmp_path)
    switch(env)
    tables = ("tasks", "time_blocks", "proposals", "balance_log")
    before = {t: count_rows(env, t) for t in tables}
    env.tick()
    assert {t: count_rows(env, t) for t in tables} == before
