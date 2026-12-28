from __future__ import annotations

from datetime import date

from planner_helpers import NY, fixed, local_utc, task

from momentum.planner import conflicts as cf

SCHOOL = fixed(NY, 2027, 2, 2, "15:00", "15:45", "school run")


def test_scenario_4_dentist_overlaps_school_run() -> None:
    dentist = cf.Span(local_utc(NY, 2027, 2, 2, 15, 30), local_utc(NY, 2027, 2, 2, 16, 15), "dentist for Mia", 11)
    found = cf.detect_block_overlaps([dentist], [SCHOOL])
    assert len(found) == 1
    assert found[0].kind == "overlap" and found[0].ids == (11,)
    assert "school run" in found[0].detail and "dentist" in found[0].detail


def test_touching_and_distant_spans_do_not_overlap() -> None:
    touching = cf.Span(local_utc(NY, 2027, 2, 2, 15, 45), local_utc(NY, 2027, 2, 2, 16, 30), "x")
    other_day = cf.Span(local_utc(NY, 2027, 2, 3, 15, 0), local_utc(NY, 2027, 2, 3, 15, 45), "y")
    assert cf.detect_block_overlaps([touching, other_day], [SCHOOL]) == []


def test_pinned_overlap_is_marked() -> None:
    pinned = fixed(NY, 2027, 2, 2, "09:00", "10:00", "standup", pinned=True)
    span = cf.Span(local_utc(NY, 2027, 2, 2, 9, 30), local_utc(NY, 2027, 2, 2, 9, 45), "z")
    assert "(pinned)" in cf.detect_block_overlaps([span], [pinned])[0].detail


def test_explicit_reminder_in_quiet_hours_is_flagged_soft_is_not() -> None:
    late = local_utc(NY, 2027, 2, 2, 22, 30)
    noon = local_utc(NY, 2027, 2, 2, 12, 0)
    early = local_utc(NY, 2027, 2, 2, 7, 59)
    found = cf.detect_quiet_reminders(
        [
            cf.ReminderSpec(1, late, True, "pay bill"),
            cf.ReminderSpec(2, noon, True, "call"),
            cf.ReminderSpec(3, late, False, "soft nudge"),
            cf.ReminderSpec(4, early, True, "meds"),
        ],
        "21:30",
        "08:00",
        NY,
    )
    assert [c.ids for c in found] == [(1,), (4,)]
    assert all(c.kind == "reminder_in_quiet_hours" and "quiet hours" in c.detail for c in found)


def test_dependency_due_inversion() -> None:
    budget = task(1, title="budget from Sam", due_date=date(2027, 2, 10))
    grant = task(2, title="submit grant", due_date=date(2027, 2, 5), depends_on=(1,))
    ok = task(3, title="later", due_date=date(2027, 2, 12), depends_on=(1,))
    found = cf.detect_dependency_inversions([budget, grant, ok])
    assert len(found) == 1 and found[0].ids == (2, 1)
    assert found[0].kind == "dependency_due_before_prerequisite"


def test_cycles_are_reported_not_raised() -> None:
    tasks = [
        task(1, depends_on=(2,)),
        task(2, depends_on=(3,)),
        task(3, depends_on=(1,)),
        task(4, depends_on=(1,)),
        task(5, depends_on=(5,)),
        task(6),
    ]
    found = cf.detect_dependency_cycles(tasks)
    assert sorted(c.ids for c in found) == [(1, 2, 3), (5,)]
    assert cf.detect_dependency_cycles([task(1), task(2, depends_on=(1,))]) == []


def test_insufficient_time_message() -> None:
    t = task(1, 360, title="study")
    found = cf.detect_insufficient_time([t], {1: 210}, 1.0)
    assert found[0].detail == "'study' needs 6 h, 3.5 h free before the deadline"
    assert cf.detect_insufficient_time([t], {1: 360}, 1.0) == []
    assert cf.detect_insufficient_time([t], {}, 1.0) == []


def test_fmt_minutes_and_needed() -> None:
    assert cf.fmt_minutes(45) == "45 min"
    assert cf.fmt_minutes(360) == "6 h"
    assert cf.fmt_minutes(210) == "3.5 h"
    assert cf.needed_minutes(30, 1.3) == 39
    assert cf.needed_minutes(10, 1.3) == 13
    assert cf.needed_minutes(60, 1.0) == 60
