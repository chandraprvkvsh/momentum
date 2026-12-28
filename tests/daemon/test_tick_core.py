"""Core tick behaviour (PLAN 5.2): firing, claims, crashes, catch-up, missed, heartbeat."""

from __future__ import annotations

import importlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from dhelpers import T0, Crash, CrashAfterSend, Env, add_instance, add_reminder, epoch, make_env, one_off

from momentum.daemon.tick import daemon_down, heartbeat_age
from momentum.db import repo


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def test_fires_within_one_tick(env: Env) -> None:
    iid = one_off(env, T0 + timedelta(seconds=45), "Call the dentist")
    env.tick()
    assert env.lines() == []
    env.advance(30)
    env.tick()
    assert env.lines() == []  # T0+30 < due
    env.advance(30)
    env.tick()  # T0+60: due 15 s ago, well inside one tick
    sent = env.lines()
    assert len(sent) == 1
    assert sent[0]["title"] == "Call the dentist"
    assert sent[0]["kind"] == "reminder"
    assert sent[0]["soft"] is False
    assert sent[0]["instance_id"] == iid
    assert sent[0]["actions"] == ["Done", "Snooze 10 min", "Snooze 1 h"]  # wave 14
    row = env.instance(iid)
    assert (
        row["status"] == "delivered" and row["late_by_s"] == 15 and row["delivered_utc"] == epoch(env.clock.now_utc())
    )
    note = env.notes()[0]
    assert note["channel"] == "capture" and note["delivered_ok"] == 1 and note["local_date"] == "2027-01-12"
    env.advance(30)
    env.tick()
    assert len(env.lines()) == 1  # not sent twice


def test_heartbeat_written_every_tick(env: Env) -> None:
    assert heartbeat_age(env.db, env.clock) is None
    env.tick()
    assert repo.get_setting(env.db, "daemon_heartbeat_utc") == epoch(T0)
    env.advance(30)
    assert heartbeat_age(env.db, env.clock) == 30
    env.tick()
    assert heartbeat_age(env.db, env.clock) == 0


def test_daemon_down_banner_data_and_catch_up_after_restart(env: Env) -> None:
    """Scenario 23: daemon down 2 h; banner data after 3 min; catch-up after restart."""
    assert daemon_down(env.db, env.clock)  # never ran
    one_off(env, T0 + timedelta(hours=1), "Water plants")
    env.tick()
    assert not daemon_down(env.db, env.clock)
    env.advance(179)
    assert not daemon_down(env.db, env.clock)
    env.advance(2)
    assert daemon_down(env.db, env.clock)  # 181 s old
    env.clock.set(T0 + timedelta(hours=2))
    assert daemon_down(env.db, env.clock)
    result = env.tick()  # restart
    assert result.resumed and not daemon_down(env.db, env.clock)
    sent = env.lines()
    assert len(sent) == 1 and sent[0]["kind"] == "digest"
    assert sent[0]["title"] == "While you were away: 1 reminder"
    assert "late by 1h 0m" in sent[0]["body"]


def test_stale_claim_returns_to_pending_and_fires(env: Env) -> None:
    rid = add_reminder(env.db)
    stale = add_instance(env.db, rid, T0 - timedelta(seconds=10), status="claimed", claimed_utc=epoch(T0) - 301)
    fresh_rid = add_reminder(env.db, "Other")
    fresh = add_instance(env.db, fresh_rid, T0 - timedelta(seconds=10), status="claimed", claimed_utc=epoch(T0) - 100)
    result = env.tick()
    assert result.released_stale == 1
    assert env.instance(stale)["status"] == "delivered"
    assert env.instance(fresh)["status"] == "claimed"  # a recent claim is left alone
    assert [x["title"] for x in env.lines()] == ["Take meds"]


def test_claim_is_conditional(env: Env) -> None:
    iid = one_off(env, T0)
    assert repo.claim_instance(env.db, iid, epoch(T0))
    env.tick()
    assert env.lines() == []  # another claimer holds it
    assert env.instance(iid)["status"] == "claimed"


def test_crash_between_send_and_mark_does_not_duplicate(env: Env) -> None:
    iid = one_off(env, T0, "Pay rent")
    env.extra_notifiers = []
    crashing = CrashAfterSend(env.notifier)
    from momentum.daemon.tick import tick

    with pytest.raises(Crash):
        tick(env.db, env.clock, [crashing], env.settings, system_zone=lambda: "UTC", dnd_probe=lambda: False)
    assert len(env.lines()) == 1  # it was shown
    assert env.instance(iid)["status"] == "claimed"
    assert env.notes() == []
    # restart: inside the 5 minute window nothing is sent again
    env.advance(30)
    env.tick()
    env.advance(200)
    env.tick()
    assert len(env.lines()) == 1
    # after the stale window the instance returns to pending and is delivered once (at-least-once)
    env.advance(100)
    result = env.tick()
    assert result.released_stale == 1
    assert len(env.lines()) == 2
    assert env.instance(iid)["status"] == "delivered"
    for _ in range(5):
        env.advance(30)
        env.tick()
    assert len(env.lines()) == 2
    assert len(env.notes(delivered_ok=1)) == 1
    assert len(repo.list_rows(env.db, "reminder_instances")) == 1


def test_unique_occurrence_key_prevents_duplicate_instances(env: Env) -> None:
    rid = add_reminder(env.db)
    first = add_instance(env.db, rid, T0, key="2027-01-12")
    assert (
        repo.insert_instance_once(
            env.db, reminder_id=rid, occurrence_key="2027-01-12", due_local="x", tz="UTC", due_utc=1
        )
        is None
    )
    env.tick()
    assert env.instance(first)["status"] == "delivered"


def test_suspend_jump_gives_one_digest_and_old_ones_become_missed(env: Env) -> None:
    ids = {
        "a": one_off(env, T0 + timedelta(hours=1), "Stretch"),
        "b": one_off(env, T0 + timedelta(hours=3, minutes=30), "Email Dana"),
        "c": one_off(env, T0 + timedelta(hours=7, minutes=50), "Buy milk"),
        "old": one_off(env, T0 - timedelta(hours=30), "Ancient"),
    }
    env.tick()  # before the suspend: only the very old one is acted on
    assert env.instance(ids["old"])["status"] == "missed"
    env.clock.set(T0 + timedelta(hours=8))  # suspend: no ticks for 8 h
    result = env.tick()
    assert result.resumed and result.digests == 1 and result.individual == 0
    sent = env.lines()
    assert len(sent) == 1
    digest = sent[0]
    assert digest["kind"] == "digest" and digest["title"] == "While you were away: 3 reminders"
    assert digest["actions"] == []
    body = digest["body"].splitlines()
    assert body == [
        "- Stretch (late by 7h 0m)",
        "- Email Dana (late by 4h 30m)",
        "- Buy milk (late by 10m)",
    ]
    assert [env.instance(ids[k])["late_by_s"] for k in ("a", "b", "c")] == [25200, 16200, 600]
    assert all(env.instance(ids[k])["status"] == "delivered" for k in ("a", "b", "c"))
    missed = env.instance(ids["old"])
    assert missed["late_by_s"] == 30 * 3600
    inbox = [n for n in env.notes() if n["instance_id"] == ids["old"]]
    assert len(inbox) == 1 and inbox[0]["channel"] == "inbox_only" and inbox[0]["delivered_ok"] == 0
    for _ in range(3):
        env.advance(30)
        env.tick()
    assert len(env.lines()) == 1


def test_overnight_suspend_scenario_22(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=datetime(2027, 1, 13, 0, 0, tzinfo=UTC))
    for hour in (1, 3, 6):
        one_off(env, datetime(2027, 1, 13, hour, 0, tzinfo=UTC), f"Item {hour}")
    env.tick()
    env.clock.set(datetime(2027, 1, 13, 6, 30, tzinfo=UTC))
    env.tick()
    sent = env.lines()
    assert len(sent) == 1 and sent[0]["title"] == "While you were away: 3 reminders"
    assert sent[0]["body"].splitlines() == [
        "- Item 1 (late by 5h 30m)",
        "- Item 3 (late by 3h 30m)",
        "- Item 6 (late by 30m)",
    ]
    for _ in range(4):
        env.advance(30)
        env.tick()
    assert len(env.lines()) == 1


def test_21_day_absence_scenario_21(env: Env) -> None:
    for day in range(1, 22):
        one_off(env, T0 + timedelta(days=day, hours=-4 + (day % 3)), f"Task {day}")
    one_off(env, T0 + timedelta(days=21, hours=20), "Recent")
    env.tick()
    env.clock.set(T0 + timedelta(days=22))
    env.tick()
    statuses = [r["status"] for r in repo.list_rows(env.db, "reminder_instances")]
    assert statuses.count("missed") == 21
    digests = [x for x in env.lines() if x["kind"] == "digest"]
    assert len(digests) == 1 and len(env.lines()) == 1
    assert all(
        not any(w in (x["title"] + x["body"]).lower() for w in ("overdue", "failed", "behind")) for x in env.lines()
    )


def test_late_single_reminder_is_a_digest_but_within_three_minutes_is_individual(env: Env) -> None:
    one_off(env, T0 - timedelta(seconds=179), "Just late")
    env.tick()
    assert env.lines()[0]["kind"] == "reminder"
    one_off(env, T0 - timedelta(seconds=180), "Catch up")
    env.tick()
    assert env.lines()[1]["kind"] == "digest"


def test_several_due_together_are_one_digest(env: Env) -> None:
    one_off(env, T0, "One")
    one_off(env, T0, "Two")
    env.tick()
    sent = env.lines()
    assert len(sent) == 1 and sent[0]["kind"] == "digest"
    assert sent[0]["title"] == "2 reminders due"
    assert sent[0]["body"].splitlines() == ["- One", "- Two"]


def test_failed_send_retries_then_falls_back_to_inbox(env: Env) -> None:
    class Down:
        channel = "desktop"

        def send(self, notification: object) -> object:
            from momentum.interfaces import DeliveryResult

            return DeliveryResult(ok=False, error="bus unavailable")

    from momentum.daemon.tick import tick

    iid = one_off(env, T0, "Pay bill")
    for expected_failures in (1, 2):
        tick(env.db, env.clock, [Down()], env.settings, system_zone=lambda: "UTC", dnd_probe=lambda: None)
        assert env.instance(iid)["status"] == "claimed"
        assert len(env.notes(instance_id=iid, delivered_ok=0)) == expected_failures
        env.advance(301)
    tick(env.db, env.clock, [Down()], env.settings, system_zone=lambda: "UTC", dnd_probe=lambda: None)
    row = env.instance(iid)
    assert row["status"] == "delivered"
    assert env.notes(instance_id=iid)[-1]["channel"] == "inbox_only"
    env.advance(301)
    tick(env.db, env.clock, [Down()], env.settings, system_zone=lambda: "UTC", dnd_probe=lambda: None)
    assert len(env.notes(instance_id=iid)) == 3


def test_notifier_exception_is_a_failure_not_a_crash(env: Env) -> None:
    class Boom:
        def send(self, notification: object) -> object:
            raise RuntimeError("dbus exploded")

    env.extra_notifiers = []
    from momentum.daemon.tick import tick

    iid = one_off(env, T0)
    tick(env.db, env.clock, [Boom(), env.notifier], env.settings, system_zone=lambda: "UTC", dnd_probe=lambda: None)
    assert env.instance(iid)["status"] == "delivered"  # the fallback notifier succeeded
    assert len(env.lines()) == 1


def test_inactive_reminder_instances_are_cancelled(env: Env) -> None:
    rid = add_reminder(env.db, active=0)
    iid = add_instance(env.db, rid, T0)
    env.tick()
    assert env.instance(iid)["status"] == "cancelled" and env.lines() == []


def test_one_off_reminder_without_instance_is_materialised_once(env: Env) -> None:
    rid = add_reminder(env.db, "Renew passport", fire_local="2027-01-12T12:00", tz="UTC")
    env.tick()
    env.tick()
    rows = repo.list_rows(env.db, "reminder_instances", where={"reminder_id": rid})
    assert len(rows) == 1 and rows[0]["occurrence_key"] == "once" and rows[0]["due_utc"] == epoch(T0)
    assert len(env.lines()) == 1


def test_open_connection_types_are_plain_sqlite(env: Env) -> None:
    assert isinstance(env.db, sqlite3.Connection)


def test_utc_helpers_roundtrip() -> None:
    assert datetime.fromtimestamp(epoch(T0), UTC) == T0


def test_failing_reminder_work_leaves_the_heartbeat_stale(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.tick()

    def boom(*_: object) -> int:
        raise sqlite3.OperationalError("boom")

    monkeypatch.setattr(importlib.import_module("momentum.daemon.tick"), "_materialise", boom)
    for _ in range(10):
        env.advance(30)
        with pytest.raises(sqlite3.OperationalError):
            env.tick()
    assert repo.get_setting(env.db, "daemon_heartbeat_utc") == epoch(T0)
    assert daemon_down(env.db, env.clock)

    monkeypatch.undo()
    env.advance(30)
    assert not env.tick().resumed  # the daemon was awake all along
    assert not daemon_down(env.db, env.clock)
