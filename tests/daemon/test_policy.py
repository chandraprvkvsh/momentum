"""Quiet hours, nudge budget, snooze policy, DND, zone change, recurrence (PLAN 4.3, 5.2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from dhelpers import (
    T0,
    Env,
    add_instance,
    add_recurring_reminder,
    add_reminder,
    epoch,
    instances_of,
    make_env,
    one_off,
    walk_fires,
)

from momentum.daemon import snooze
from momentum.db import repo

# ----------------------------------------------------------------------------- quiet hours and budget


def test_soft_item_in_quiet_hours_waits_but_explicit_fires(tmp_path: Path) -> None:
    start = datetime(2027, 1, 12, 22, 0, tzinfo=UTC)
    env = make_env(tmp_path, start=start)
    soft = one_off(env, start, "Tidy desk", cls="soft")
    explicit = one_off(env, start, "Take evening meds", cls="explicit")
    result = env.tick()
    assert result.deferred_soft == 1
    sent = env.lines()
    assert [x["title"] for x in sent] == ["Take evening meds"]  # fires in quiet hours; warning is a confirm-time matter
    assert env.instance(soft)["status"] == "pending"
    assert env.instance(explicit)["status"] == "delivered"
    env.clock.set(datetime(2027, 1, 13, 7, 59, tzinfo=UTC))
    env.tick()
    assert len(env.lines()) == 1
    env.clock.set(datetime(2027, 1, 13, 8, 0, tzinfo=UTC))
    env.tick()
    sent = env.lines()
    assert len(sent) == 2 and sent[1]["kind"] == "digest" and sent[1]["soft"] is True
    assert sent[1]["title"] == "While you were away: 1 reminder"
    assert "late by 10h 0m" in sent[1]["body"]


def test_quiet_hours_use_the_current_zone(tmp_path: Path) -> None:
    # 22:00 UTC is 17:00 in New York: not quiet there, so a soft item fires.
    start = datetime(2027, 1, 12, 22, 0, tzinfo=UTC)
    env = make_env(tmp_path, start=start, zone="America/New_York")
    one_off(env, start, "Tidy desk", cls="soft")
    env.tick()
    assert len(env.lines()) == 1


def test_nudge_budget_scenario_25(tmp_path: Path) -> None:
    env = make_env(tmp_path, nudge_budget=6)
    soft_ids = [one_off(env, T0 + timedelta(minutes=i), f"Soft {i}", cls="soft") for i in range(12)]
    explicit_ids = [
        one_off(env, T0 + timedelta(minutes=5), "Explicit A"),
        one_off(env, T0 + timedelta(minutes=10), "Explicit B"),
    ]
    env.tick_every(60, T0 + timedelta(minutes=30))
    sent = env.lines()
    soft_sent = [x for x in sent if x["soft"]]
    explicit_sent = [x["title"] for x in sent if not x["soft"]]
    assert len(soft_sent) <= 6 and all(x["kind"] == "reminder" for x in soft_sent)
    assert len(soft_sent) == 6
    assert sorted(explicit_sent) == ["Explicit A", "Explicit B"]
    assert all(env.instance(i)["status"] == "delivered" for i in explicit_ids)
    pending = [i for i in soft_ids if env.instance(i)["status"] == "pending"]
    assert len(pending) == 6
    assert len(env.notes(soft=1, delivered_ok=1)) == 6
    # next allowed time (next morning): the overflow rolls into one digest
    env.clock.set(datetime(2027, 1, 13, 9, 0, tzinfo=UTC))
    env.tick()
    digests = [x for x in env.lines() if x["kind"] == "digest"]
    assert len(digests) == 1 and digests[0]["title"] == "While you were away: 6 reminders"
    assert all(env.instance(i)["status"] == "delivered" for i in soft_ids)
    assert len(env.notes(soft=1, delivered_ok=1, local_date="2027-01-13")) == 1


def test_budget_zero_blocks_soft_but_not_explicit(tmp_path: Path) -> None:
    env = make_env(tmp_path, nudge_budget=0)
    one_off(env, T0, "Soft", cls="soft")
    one_off(env, T0, "Hard", cls="explicit")
    env.tick()
    assert [x["title"] for x in env.lines()] == ["Hard"]


def test_budget_is_per_local_day(tmp_path: Path) -> None:
    env = make_env(tmp_path, nudge_budget=1)
    a = one_off(env, T0, "A", cls="soft")
    b = one_off(env, T0 + timedelta(minutes=1), "B", cls="soft")
    env.tick()
    env.advance(60)
    env.tick()
    assert env.instance(a)["status"] == "delivered" and env.instance(b)["status"] == "pending"


# ----------------------------------------------------------------------------- snooze


def test_snooze_x3_then_inbox_card_scenario_26(env_snooze: Env) -> None:
    env = env_snooze
    iid = one_off(env, T0, "Send invoice")
    for round_no in range(1, 4):
        env.tick()
        assert len(env.lines()) == round_no
        assert snooze.apply_snooze(env.db, iid, "10m", epoch(env.clock.now_utc()), "UTC")
        assert env.instance(iid)["snooze_count"] == round_no and env.instance(iid)["status"] == "pending"
        env.advance(10 * 60)
    env.tick()  # the 4th time it is due
    assert len(env.lines()) == 3  # no 4th desktop notification
    row = env.instance(iid)
    assert row["status"] == "delivered" and row["snooze_count"] == 3
    card = env.notes(instance_id=iid)[-1]
    assert card["channel"] == "inbox_only" and card["read_utc"] is None
    assert card["body"] == "Reschedule, make it smaller, or let it go?"
    env.advance(3600)
    env.tick()
    assert len(env.lines()) == 3


@pytest.fixture
def env_snooze(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def test_snooze_option_targets() -> None:
    now = datetime(2027, 1, 12, 14, 7, tzinfo=UTC)
    assert snooze.SNOOZE_OPTIONS == ("10m", "1h", "evening", "tomorrow")
    assert snooze.snooze_target("10m", now, "UTC")[0] == now + timedelta(minutes=10)
    assert snooze.snooze_target("1h", now, "UTC")[0] == now + timedelta(hours=1)
    assert snooze.snooze_target("evening", now, "UTC") == (datetime(2027, 1, 12, 19, 0, tzinfo=UTC), "2027-01-12T19:00")
    late = datetime(2027, 1, 12, 20, 30, tzinfo=UTC)
    assert snooze.snooze_target("evening", late, "UTC")[0] == late + timedelta(hours=1)
    assert snooze.snooze_target("tomorrow", now, "UTC") == (datetime(2027, 1, 13, 9, 0, tzinfo=UTC), "2027-01-13T09:00")
    # in New York, 19:00 local is 00:00 UTC next day; DST is applied through the zone rules
    assert snooze.snooze_target("evening", now, "America/New_York")[0] == datetime(2027, 1, 13, 0, 0, tzinfo=UTC)
    spring = datetime(2027, 3, 13, 15, 0, tzinfo=UTC)  # day before US spring forward
    assert snooze.snooze_target("tomorrow", spring, "America/New_York")[0] == datetime(2027, 3, 14, 13, 0, tzinfo=UTC)
    with pytest.raises(ValueError, match="option"):
        snooze.snooze_target("later", now, "UTC")


def test_needs_inbox_escalation_after_three() -> None:
    assert [snooze.needs_inbox_escalation(n) for n in range(5)] == [False, False, False, True, True]


def test_actions_are_conditional_updates(env_snooze: Env) -> None:
    env = env_snooze
    iid = one_off(env, T0)
    env.tick()
    now_s = epoch(env.clock.now_utc())
    assert snooze.handle_action(env.db, iid, "snooze_1h", now_s, "UTC")
    assert env.instance(iid)["due_utc"] == now_s + 3600 and env.instance(iid)["status"] == "pending"
    assert snooze.handle_action(env.db, iid, "done", now_s, "UTC")
    assert env.instance(iid)["status"] == "acknowledged"
    assert not snooze.handle_action(env.db, iid, "snooze_1h", now_s + 5, "UTC")  # already acknowledged
    assert env.instance(iid)["status"] == "acknowledged"
    assert not snooze.handle_action(env.db, iid, "unknown", now_s, "UTC")
    assert not snooze.handle_action(env.db, 9999, "done", now_s, "UTC")


def test_snooze_records_task_event(env_snooze: Env) -> None:
    env = env_snooze
    tid = repo.insert_task(env.db, epoch(T0), title="Write", next_action="Open")
    rid = add_reminder(env.db, task_id=tid)
    iid = add_instance(env.db, rid, T0)
    assert snooze.apply_snooze(env.db, iid, "1h", epoch(T0), "UTC")
    assert [e["event"] for e in repo.list_task_events(env.db, task_id=tid)] == ["snoozed"]


# ----------------------------------------------------------------------------- DND


@pytest.mark.parametrize(("probe", "expected"), [(True, 1), (False, 0), (None, None)])
def test_dnd_is_recorded_and_notification_still_sent(env_snooze: Env, probe: bool | None, expected: int | None) -> None:
    env = env_snooze
    env.dnd = probe
    iid = one_off(env, T0)
    env.tick()
    assert len(env.lines()) == 1  # sent anyway
    note = env.notes(instance_id=iid)[0]
    assert note["dnd_active"] == expected and note["read_utc"] is None and note["delivered_ok"] == 1


# ----------------------------------------------------------------------------- zone change


def test_zone_change_only_creates_one_pending_prompt_scenario_13(tmp_path: Path) -> None:
    ny = "America/New_York"
    start = datetime(2027, 1, 12, 16, 0, tzinfo=UTC)
    env = make_env(tmp_path, start=start, zone=ny)
    meds = add_recurring_reminder(env.db, "Meds", "FREQ=DAILY", "2027-01-12T08:00", None, "floating", created=start)
    call = add_recurring_reminder(env.db, "Call", "FREQ=DAILY", "2027-01-12T10:00", ny, "fixed_zone", created=start)
    env.tick()
    meds_before = instances_of(env.db, meds)[0]
    call_before = instances_of(env.db, call)[0]
    assert meds_before["due_utc"] == epoch(datetime(2027, 1, 13, 13, 0, tzinfo=UTC))  # 08:00 EST
    assert call_before["due_utc"] == epoch(datetime(2027, 1, 13, 15, 0, tzinfo=UTC))  # 10:00 EST

    env.system_zone_value = "Europe/Berlin"  # the laptop travels
    for _ in range(3):
        env.advance(30)
        env.tick()
    prompts = env.notes(kind="system")
    assert len(prompts) == 1  # ONE prompt however many ticks
    assert prompts[0]["body"] == "You seem to be in Europe/Berlin now. Switch?"
    assert prompts[0]["channel"] == "inbox_only" and prompts[0]["read_utc"] is None
    assert env.lines() == []
    assert repo.get_setting(env.db, "current_tz") == ny
    assert instances_of(env.db, meds)[0]["due_utc"] == meds_before["due_utc"]  # nothing recomputed
    assert instances_of(env.db, meds)[0]["tz"] == ny

    repo.set_setting(env.db, "current_tz", "Europe/Berlin", epoch(env.clock.now_utc()))  # owner confirms
    env.tick()
    meds_after = instances_of(env.db, meds)[0]
    call_after = instances_of(env.db, call)[0]
    assert meds_after["tz"] == "Europe/Berlin"
    assert meds_after["due_utc"] == epoch(datetime(2027, 1, 13, 7, 0, tzinfo=UTC))  # 08:00 CET
    assert meds_after["due_local"] == "2027-01-13T08:00"
    assert call_after["due_utc"] == call_before["due_utc"] and call_after["tz"] == ny  # fixed zone: same instant
    local_call = datetime.fromtimestamp(call_after["due_utc"], UTC).astimezone(ZoneInfo("Europe/Berlin"))
    assert local_call.strftime("%H:%M") == "16:00"
    assert len(env.notes(kind="system")) == 1
    assert repo.get_setting(env.db, "daemon_zone_prompt") is None  # cleared once the zones agree


def test_missing_current_tz_setting_never_prompts(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.db.execute("DELETE FROM settings WHERE key='current_tz'")
    env.system_zone_value = "Europe/Berlin"
    env.tick()
    assert env.notes(kind="system") == []


def test_new_zone_after_new_trip_prompts_again(tmp_path: Path) -> None:
    env = make_env(tmp_path, zone="America/New_York")
    env.system_zone_value = "Europe/Berlin"
    env.tick()
    env.system_zone_value = "Asia/Tokyo"
    env.tick()
    bodies = [n["body"] for n in env.notes(kind="system")]
    assert bodies == ["You seem to be in Europe/Berlin now. Switch?", "You seem to be in Asia/Tokyo now. Switch?"]


# ----------------------------------------------------------------------------- recurrence and DST


def test_next_recurring_instance_materialised_exactly_once(env_snooze: Env) -> None:
    env = env_snooze
    rid = add_recurring_reminder(env.db, "Stretch", "FREQ=DAILY", "2027-01-12T08:00", "UTC", "fixed_zone")
    for _ in range(4):
        env.tick()
        env.advance(30)
    rows = instances_of(env.db, rid)
    assert len(rows) == 1 and rows[0]["occurrence_key"] == "2027-01-13"
    assert rows[0]["due_utc"] == epoch(datetime(2027, 1, 13, 8, 0, tzinfo=UTC)) and rows[0]["status"] == "pending"
    env.clock.set(datetime(2027, 1, 13, 8, 0, tzinfo=UTC))
    env.tick()  # fires; once it is resolved the next one is created (and only that one)
    assert len(env.lines()) == 1
    rows = instances_of(env.db, rid)
    assert [r["occurrence_key"] for r in rows] == ["2027-01-13", "2027-01-14"]
    assert [r["status"] for r in rows] == ["delivered", "pending"]
    for _ in range(3):
        env.advance(30)
        env.tick()
    assert len(instances_of(env.db, rid)) == 2 and len(env.lines()) == 1


def test_recurring_backlog_after_absence_is_missed_not_spammed(env_snooze: Env) -> None:
    env = env_snooze
    rid = add_recurring_reminder(env.db, "Stretch", "FREQ=DAILY", "2027-01-12T08:00", "UTC", "fixed_zone")
    env.tick()
    env.clock.set(datetime(2027, 2, 2, 12, 0, tzinfo=UTC))  # three weeks later
    env.tick()
    rows = instances_of(env.db, rid)
    statuses = [r["status"] for r in rows]
    assert statuses.count("missed") >= 19 and statuses.count("pending") == 1
    digests = [x for x in env.lines() if x["kind"] == "digest"]
    assert len(digests) <= 1
    keys = [r["occurrence_key"] for r in rows]
    assert len(keys) == len(set(keys))


def test_long_absence_leaves_one_inbox_row_per_repeating_reminder(env_snooze: Env) -> None:
    env = env_snooze
    pills = add_recurring_reminder(env.db, "Pills", "FREQ=DAILY", "2027-01-12T08:00", "UTC", "fixed_zone")
    walk = add_recurring_reminder(env.db, "Walk", "FREQ=DAILY", "2027-01-12T09:00", "UTC", "fixed_zone")
    env.tick()
    env.clock.set(datetime(2027, 3, 13, 12, 0, tzinfo=UTC))  # 60 days without a tick
    result = env.tick()
    inbox = env.notes(channel="inbox_only")
    assert sorted(n["title"] for n in inbox) == ["Pills", "Walk"]
    for rid, title, late in ((pills, "Pills", "28h 0m"), (walk, "Walk", "27h 0m")):
        missed = [r for r in instances_of(env.db, rid) if r["status"] == "missed"]
        assert len(missed) == 59, "every occurrence is still recorded as missed"
        note = next(n for n in inbox if n["title"] == title)
        assert note["body"] == f"Not shown 59 times (latest late by {late})"
        assert note["instance_id"] == missed[-1]["id"]
    assert result.missed == 118
    env.advance(30)
    env.tick()
    assert len(env.notes(channel="inbox_only")) == 2


def test_one_missed_occurrence_and_a_later_absence_keep_their_own_rows(env_snooze: Env) -> None:
    env = env_snooze
    add_recurring_reminder(env.db, "Pills", "FREQ=DAILY", "2027-01-12T08:00", "UTC", "fixed_zone")
    env.tick()
    for day in (14, 16):  # each time exactly one occurrence is more than 24 hours old
        env.clock.set(datetime(2027, 1, day, 12, 0, tzinfo=UTC))
        env.tick()
    assert [n["body"] for n in env.notes(channel="inbox_only")] == ["Not shown at the time (late by 28h 0m)"] * 2


def test_dst_us_spring_scenario_10(env_snooze: Env) -> None:
    env = env_snooze
    ny = "America/New_York"
    created = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
    env.clock.set(created)
    rid = add_recurring_reminder(
        env.db, "Evening pills", "FREQ=DAILY", "2027-03-10T02:30", ny, "fixed_zone", created=created
    )
    rows = walk_fires(env, rid, 6)
    got = {
        r["occurrence_key"]: (datetime.fromtimestamp(r["due_utc"], UTC).strftime("%Y-%m-%dT%H:%MZ"), r["dst_adjusted"])
        for r in rows
    }
    assert got == {
        "2027-03-11": ("2027-03-11T07:30Z", 0),  # EST
        "2027-03-12": ("2027-03-12T07:30Z", 0),
        "2027-03-13": ("2027-03-13T07:30Z", 0),
        "2027-03-14": ("2027-03-14T07:30Z", 1),  # 02:30 does not exist: 03:30 EDT, dst_adjusted
        "2027-03-15": ("2027-03-15T06:30Z", 0),  # EDT
        "2027-03-16": ("2027-03-16T06:30Z", 0),
    }
    assert all(r["status"] == "delivered" for r in rows)


def test_dst_eu_fall_scenario_11_fires_exactly_once(env_snooze: Env) -> None:
    env = env_snooze
    created = datetime(2027, 10, 29, 12, 0, tzinfo=UTC)
    env.clock.set(created)
    rid = add_recurring_reminder(
        env.db, "Early pills", "FREQ=DAILY", "2027-10-29T01:30", "Europe/London", "fixed_zone", created=created
    )
    walk_fires(env, rid, 2)  # 10-30 and 10-31
    env.clock.set(datetime(2027, 10, 31, 1, 31, tzinfo=UTC))  # the repeated 01:30 has passed
    env.tick()
    assert len(env.lines()) == 2
    rows = walk_fires(env, rid, 1)  # 11-01
    keys = {r["occurrence_key"]: (datetime.fromtimestamp(r["due_utc"], UTC), r["dst_adjusted"]) for r in rows}
    assert keys["2027-10-30"] == (datetime(2027, 10, 30, 0, 30, tzinfo=UTC), 0)  # BST
    assert keys["2027-10-31"] == (datetime(2027, 10, 31, 0, 30, tzinfo=UTC), 0)  # first 01:30, fires once
    assert keys["2027-11-01"] == (datetime(2027, 11, 1, 1, 30, tzinfo=UTC), 0)  # GMT
    on_31 = [r for r in instances_of(env.db, rid) if r["occurrence_key"] == "2027-10-31"]
    assert len(on_31) == 1
    assert len([x for x in env.lines() if x["body"].startswith("Due at 01:30")]) == 3


def test_dst_southern_hemisphere_scenario_12(env_snooze: Env) -> None:
    env = env_snooze
    created = datetime(2027, 3, 24, 12, 0, tzinfo=UTC)
    env.clock.set(created)
    rid = add_recurring_reminder(
        env.db,
        "Sunday review",
        "FREQ=WEEKLY;BYDAY=SU",
        "2027-03-24T02:30",
        "Australia/Sydney",
        "fixed_zone",
        created=created,
    )
    rows = walk_fires(env, rid, 3)
    got = {r["occurrence_key"]: datetime.fromtimestamp(r["due_utc"], UTC) for r in rows}
    assert got == {
        "2027-03-28": datetime(2027, 3, 27, 15, 30, tzinfo=UTC),  # AEDT, UTC+11
        "2027-04-04": datetime(2027, 4, 3, 15, 30, tzinfo=UTC),  # ambiguous 02:30: first occurrence (AEDT)
        "2027-04-11": datetime(2027, 4, 10, 16, 30, tzinfo=UTC),  # AEST, UTC+10
    }
    assert len(rows) == 3 and all(r["status"] == "delivered" for r in rows)


def test_floating_follows_current_zone_fixed_stays_pinned(tmp_path: Path) -> None:
    env = make_env(tmp_path, zone="Europe/Berlin")
    created = T0
    floating = add_recurring_reminder(
        env.db, "Float", "FREQ=DAILY", "2027-01-12T08:00", None, "floating", created=created
    )
    fixed = add_recurring_reminder(
        env.db, "Fixed", "FREQ=DAILY", "2027-01-12T08:00", "Asia/Tokyo", "fixed_zone", created=created
    )
    env.tick()
    f = instances_of(env.db, floating)[0]
    x = instances_of(env.db, fixed)[0]
    assert f["tz"] == "Europe/Berlin" and f["due_utc"] == epoch(datetime(2027, 1, 13, 7, 0, tzinfo=UTC))
    assert x["tz"] == "Asia/Tokyo" and x["due_utc"] == epoch(datetime(2027, 1, 12, 23, 0, tzinfo=UTC))
