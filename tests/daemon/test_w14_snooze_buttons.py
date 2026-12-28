"""Wave 14 decision: the desktop notification's snooze matches the console and voice default (10 min); 1 h stays as a
second button. Both go through the same conditional update as before."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from dhelpers import T0, epoch, make_env, one_off

from momentum.daemon import notifiers, snooze, tick


def test_reminder_offers_done_snooze_10_min_and_1_h(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    one_off(env, T0 + timedelta(seconds=10), "Call the bank")
    env.advance(30)
    env.tick()
    assert env.lines()[0]["actions"] == ["Done", "Snooze 10 min", "Snooze 1 h"]
    assert tick.ACTION_LABELS[1] == "Snooze 10 min"


def test_every_button_has_a_bus_key() -> None:
    assert notifiers.ACTION_KEYS == {"Done": "done", "Snooze 10 min": "snooze_10m", "Snooze 1 h": "snooze_1h"}


def test_snooze_10_min_button_is_a_conditional_update(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    iid = one_off(env, T0)
    env.tick()
    now_s = epoch(env.clock.now_utc())
    assert snooze.handle_action(env.db, iid, "snooze_10m", now_s, "UTC")
    assert env.instance(iid)["due_utc"] == now_s + 600 and env.instance(iid)["status"] == "pending"
    assert snooze.handle_action(env.db, iid, "done", now_s, "UTC")
    assert not snooze.handle_action(env.db, iid, "snooze_10m", now_s + 5, "UTC")  # already acknowledged
