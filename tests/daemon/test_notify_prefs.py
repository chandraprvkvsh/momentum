"""The notification switches saved in Settings > Notifications: master, per kind, snooze, minimum gap."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from dhelpers import NOW_S, T0, make_env, one_off
from phelpers import add_task, daily_plan_on, seed_overload, set_mode

from momentum.daemon import prefs

HOUR = timedelta(hours=1)


def _save(env, **kw) -> None:  # type: ignore[no-untyped-def]
    now_s = int(env.clock.now_utc().timestamp())
    groups = {gid: True for gid, *_ in prefs.GROUPS}
    groups.update(kw.pop("groups", {}))
    prefs.save_switches(env.db, master=kw.pop("master", True), groups=groups, now_s=now_s)


def test_defaults_keep_the_old_behaviour(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    loaded = prefs.load(env.db)
    assert loaded.master and loaded.min_gap_min == 0 and loaded.snooze_until == 0
    assert all(loaded.group_on(gid) for gid, *_ in prefs.GROUPS if gid not in prefs.DEFAULT_OFF)
    one_off(env, T0)
    env.tick()
    assert [x["kind"] for x in env.lines()] == ["reminder"]


def test_master_off_sends_nothing_but_the_inbox_keeps_the_notice(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    iid = one_off(env, T0, "Ring the vet")
    _save(env, master=False)
    result = env.tick()
    assert env.lines() == [] and result.muted == 1
    rows = env.notes()
    assert len(rows) == 1
    assert (rows[0]["channel"], rows[0]["delivered_ok"]) == ("inbox_only", 0)
    assert env.instance(iid)["status"] == "delivered", "it is not retried every tick"


def test_reminders_switch_off_mutes_reminders_only(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    one_off(env, T0, "Ring the vet")
    _save(env, groups={"reminders": False})
    env.tick()
    assert env.lines() == []
    assert [r["channel"] for r in env.notes()] == ["inbox_only"]


def test_snooze_holds_reminders_then_releases_them(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    iid = one_off(env, T0, "Ring the vet")
    prefs.set_snooze(env.db, 15, now_s=NOW_S)
    env.tick()
    assert env.lines() == [] and env.instance(iid)["status"] == "pending"
    env.advance(16 * 60)
    env.tick()
    assert len(env.lines()) == 1 and env.instance(iid)["status"] == "delivered"


def test_snooze_choices_are_15_and_60_only(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    for bad in (5, 30, -1):
        try:
            prefs.set_snooze(env.db, bad, now_s=NOW_S)
        except ValueError:
            continue
        raise AssertionError(f"{bad} should be refused")
    assert prefs.set_snooze(env.db, 60, now_s=NOW_S) == NOW_S + 3600
    assert prefs.set_snooze(env.db, 0, now_s=NOW_S) == 0


def test_minimum_gap_spaces_out_soft_nudges_but_not_explicit_reminders(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    prefs.save_gap(env.db, 30, now_s=NOW_S)
    one_off(env, T0, "Soft one", cls="soft")
    one_off(env, T0 + timedelta(minutes=10), "Soft two", cls="soft")
    one_off(env, T0 + timedelta(minutes=11), "Explicit")
    env.tick()
    env.advance(11 * 60)
    env.tick()
    titles = [x["title"] for x in env.lines()]
    assert any("Soft one" in t for t in titles) and not any("Soft two" in t for t in titles)
    assert any("Explicit" in t for t in titles), "a reminder you set yourself is not held by the gap"
    env.advance(30 * 60)
    env.tick()
    assert any("Soft two" in x["title"] or "Soft two" in x["body"] for x in env.lines())


def test_gap_value_is_validated(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    for bad in (-1, 241):
        try:
            prefs.save_gap(env.db, bad, now_s=NOW_S)
        except ValueError as exc:
            assert "between 0 and 240" in str(exc)
        else:
            raise AssertionError("expected ValueError")


def test_plan_checkin_switch_blocks_the_daily_plan(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    add_task(env.db, "Write the report", estimate_min=60, due_date="2027-01-12")
    daily_plan_on(env)
    _save(env, groups={"plan_checkins": False})
    env.tick()
    assert env.lines() == []
    _save(env, groups={"plan_checkins": True})
    env.advance(16 * 60)
    env.tick()
    assert [x["kind"] for x in env.lines()] == ["daily_plan"]


def test_adjustments_switch_blocks_the_bundle_notice_but_the_card_stays(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    add_task(env.db, "Write the report", estimate_min=60, due_date="2027-01-15")
    set_mode(env, "notify")
    _save(env, groups={"adjustments": False})
    result = env.tick()
    assert result.bundles_created == 1 and result.bundles_notified == 0 and env.lines() == []
    _save(env, groups={"adjustments": True})
    env.advance(16 * 60)
    assert env.tick().bundles_notified == 1


def test_master_off_blocks_the_proactive_notices_too(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    seed_overload(env)
    set_mode(env, "notify")
    daily_plan_on(env)
    _save(env, master=False)
    for _ in range(4):
        env.tick()
        env.advance(HOUR)
    assert env.lines() == []
