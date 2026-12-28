"""D13: calendar events and protected blocks titled with a target's keywords count toward Balance
(done once their time has passed, planned before), an optional fact line counts work blocks ending after 22:00 (only
when the owner turned it on), and the Today card never says "Nothing counted yet" when something is logged."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from momentum._core.timeutil.zones import utc_to_local
from test_service import SETTINGS, T0, TZ, add_block, gather, row  # type: ignore[import-not-found]

from momentum.balance import core, service, store
from momentum.daemon.copy import assert_clean_strict


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)  # London is UTC+0 in November; Mon 23 .. Sun 29


def test_a_past_calendar_event_with_a_keyword_counts_and_a_future_one_is_planned(db: sqlite3.Connection) -> None:
    add_block(db, "Gym session", at(24, 18), 60, kind="fixed")  # Tuesday, over
    add_block(db, "Gym session", at(24, 18, 30), 60, kind="fixed")  # same day: one distinct day
    add_block(db, "Run with Sam", at(26, 7), 45, kind="fixed")  # Thursday, over
    add_block(db, "Yoga class", at(28, 9), 60, kind="fixed")  # Saturday, still ahead
    add_block(db, "Dentist", at(25, 9), 60, kind="fixed")  # no keyword: counts for nothing
    r = row(gather(db), "exercise")
    assert (r.done, r.planned) == (2, 1)


def test_a_protected_rest_block_counts_once_its_time_has_passed(db: sqlite3.Connection) -> None:
    add_block(db, "Rest", at(22, 14), 60, kind="fixed")  # the Sunday before this week: not in the week
    add_block(db, "Rest", at(23, 14), 60, kind="fixed")
    add_block(db, "Time together", at(25, 19), 90, kind="fixed")
    view = gather(db)
    assert row(view, "rest").done == 1 and row(view, "quality_time").done == 1


def test_titles_are_matched_only_to_count_and_never_shown(db: sqlite3.Connection) -> None:
    add_block(db, "Gym with SECRET-NAME", at(24, 18), 60, kind="fixed")
    view = gather(db)
    assert "SECRET-NAME" not in repr(service.to_json(view)) and row(view, "exercise").done == 1


def test_late_work_line_is_off_unless_the_owner_turned_it_on(db: sqlite3.Connection) -> None:
    add_block(db, "Write the report", at(24, 21, 30), 90, status="done")  # ends 23:00
    view = gather(db)
    assert view.late_work is None and service.to_json(view)["late_work"] is None
    store.set_late_work(db, True, now_s=int(T0.timestamp()))
    view = gather(db)
    assert view.late_work == 1
    assert service.to_json(view)["late_work"] == "1 work block ended after 22:00 this week."


def test_late_work_counts_work_blocks_that_ended_after_22_this_week_only(db: sqlite3.Connection) -> None:
    store.set_late_work(db, True, now_s=int(T0.timestamp()))
    add_block(db, "Write the report", at(23, 21, 30), 90, status="done")  # ends 23:00: counts
    add_block(db, "Fix the build", at(24, 22, 0), 120, status="committed")  # ends 00:00 next day: counts
    add_block(db, "Invoices", at(25, 20, 0), 110, status="done")  # ends 21:50: no
    add_block(db, "Deep work", at(26, 21, 0), 75, kind="fixed")  # keyword event, ends 22:15: counts
    add_block(db, "Standup", at(26, 21, 30), 60, kind="fixed")  # a meeting, not work: no
    add_block(db, "Late draft", at(22, 21, 0), 120, status="done")  # last week: no
    add_block(db, "Tonight", at(27, 21, 0), 120)  # has not ended yet at 10:00 today: no
    assert gather(db).late_work == 3
    line = core.late_work_line(3)
    assert line == "3 work blocks ended after 22:00 this week."
    assert_clean_strict(line)


def test_late_work_uses_the_local_clock_not_utc(db: sqlite3.Connection) -> None:
    store.set_late_work(db, True, now_s=int(T0.timestamp()))
    ny = "America/New_York"
    # 22:30 UTC on Tuesday is 17:30 in New York: not late there
    end_local = utc_to_local(at(24, 22, 30), ny)
    assert end_local.hour == 17
    add_block(db, "Spreadsheet", at(24, 21, 0), 90, status="done")
    assert service.gather(db, now=T0, tz=ny, settings=SETTINGS).late_work == 0
    assert service.gather(db, now=T0, tz=TZ, settings=SETTINGS).late_work == 1


def test_the_late_work_switch_round_trips(db: sqlite3.Connection) -> None:
    assert store.late_work_enabled(db) is False
    store.set_late_work(db, True, now_s=1)
    assert store.late_work_enabled(db) is True
    store.set_late_work(db, False, now_s=2)
    assert store.late_work_enabled(db) is False
