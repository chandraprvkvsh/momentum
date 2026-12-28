from __future__ import annotations

from datetime import date, datetime

import pytest
from planner_helpers import NY, avail, check_invariants, fixed, local_utc, minutes, task

from momentum.interfaces import AvailabilityWindow, FixedBlock
from momentum.planner import placement as pl
from momentum.planner.capacity import CapacityOverride
from momentum.timeutil.zones import local_to_utc, utc_to_local

QUIET = ("21:30", "08:00")
SUN_NOON = local_utc(NY, 2027, 1, 31, 12, 0)  # Sunday, no DST change nearby


def run(tasks, fixed_blocks=(), availability=None, cap=300, buffer=1.3, days=7, now=SUN_NOON, tz=NY, **kw):
    availability = avail() if availability is None else availability
    kw.setdefault("quiet", QUIET)
    proposal = pl.place(tasks, fixed_blocks, availability, cap, buffer, days, now=now, tz=tz, **kw)
    check_invariants(
        proposal,
        tasks,
        list(fixed_blocks),
        cap=cap,
        buffer=buffer,
        tz=tz,
        now=now,
        overrides=kw.get("overrides", ()),
        quiet=kw["quiet"],
        committed_load=kw.get("committed_load"),
    )
    return proposal


def local_days(proposal, task_id=None) -> list[date]:
    return sorted({utc_to_local(b.start_utc, NY).date() for b in proposal.adds if task_id in (None, b.task_id)})


def test_simple_first_fit_with_buffer() -> None:
    p = run([task(1, 60)])
    assert len(p.adds) == 1 and not p.unplaced
    block = p.adds[0]
    assert minutes(block) == 78  # 60 x 1.3
    assert utc_to_local(block.start_utc, NY) == datetime(2027, 1, 31, 12, 0)  # first free slot, aligned
    assert block.tz == NY


def test_never_before_now_and_aligned_to_five_minutes() -> None:
    p = run([task(1, 30)], now=local_utc(NY, 2027, 1, 31, 12, 3))
    assert utc_to_local(p.adds[0].start_utc, NY) == datetime(2027, 1, 31, 12, 5)


def test_scenario_1_student_study_spread_no_class_overlap() -> None:
    classes = [fixed(NY, 2027, 2, d, "09:00", "12:00", "class", pinned=True) for d in (1, 3, 5)]
    lab = task(1, 120, title="lab report", due_date=date(2027, 2, 3))
    study = task(2, 360, title="study chem", due_date=date(2027, 2, 5), energy="high")
    p = run([study, lab], classes)
    assert not p.unplaced and not p.conflicts
    assert len(local_days(p, 2)) >= 3
    assert sum(minutes(b) for b in p.adds if b.task_id == 2) == 468
    lab_end = max(b.end_utc for b in p.adds if b.task_id == 1)
    assert utc_to_local(lab_end, NY).date() <= date(2027, 2, 3)
    for b in p.adds:
        for c in classes:
            assert b.end_utc <= c.start_utc or b.start_utc >= c.end_utc
    per_day: dict[date, int] = {}
    for b in p.adds:
        d = utc_to_local(b.start_utc, NY).date()
        per_day[d] = per_day.get(d, 0) + minutes(b)
    assert max(per_day.values()) <= 300


def test_scenario_5_all_tomorrow_fills_cap_and_explains_the_rest() -> None:
    estimates = [120, 60, 90, 45, 150, 30, 75, 100, 60, 90, 120, 80, 150, 150]
    assert len(estimates) == 14 and sum(estimates) == 1320  # 22 h
    tasks = [task(i + 1, e, due_date=date(2027, 2, 1), created_utc=i) for i, e in enumerate(estimates)]
    p = run(tasks, now=local_utc(NY, 2027, 1, 31, 20, 30))  # evening: only tomorrow is left
    placed = {b.task_id for b in p.adds}
    assert placed and len(p.unplaced) == 14 - len(placed) > 0
    total = sum(minutes(b) for b in p.adds)
    assert total <= 300
    for u in p.unplaced:
        assert "free before the deadline (2027-02-01)" in u.reason and u.reason.startswith("needs ")
    assert {c.kind for c in p.conflicts} == {"insufficient_time"}
    assert all(utc_to_local(b.start_utc, NY).date() == date(2027, 2, 1) for b in p.adds)


def test_unplaced_reason_numbers_are_precise() -> None:
    # Monday 08:00-12:00 window = 4 h free; the task needs 6 h x 1.0
    window = avail("08:00", "11:30", weekdays=[0])
    t = task(1, 360, title="study", due_date=date(2027, 2, 1))
    p = run([t], availability=window, buffer=1.0, quiet=None)
    assert not p.adds
    # the 3.5 h window is capped by the 180 min per task per day limit, so 3 h is what can be used
    assert p.unplaced[0].reason == "needs 6 h (estimate 6 h x buffer 1), 3 h free before the deadline (2027-02-01)"


def test_task_without_due_date_beyond_horizon_reason() -> None:
    p = run([task(1, 480)], availability=avail("09:00", "09:30"), days=2, buffer=1.0)
    assert p.unplaced[0].reason.endswith("free in the next 2 days")


def test_past_due_task_goes_into_the_nearest_free_time_before_other_work() -> None:
    p = run([task(1, 30), task(2, 30, due_date=date(2027, 1, 30))], place_overdue=True)
    assert not p.unplaced
    first = min(p.adds, key=lambda b: b.start_utc)
    assert first.task_id == 2, "the task whose date has passed takes the first free slot"


def test_past_due_task_is_refused_by_default_so_moving_it_past_its_date_is_infeasible() -> None:
    p = run([task(1, 30, due_date=date(2027, 1, 30))])
    assert not p.adds and "has passed" in p.unplaced[0].reason


def test_past_due_date_reason() -> None:
    p = run([task(1, 30, due_date=date(2027, 1, 30))], availability=avail("09:00", "09:30"), days=1, place_overdue=True)
    assert not p.adds
    assert p.unplaced[0].reason.startswith("the due date 2027-01-30 has passed: needs ")
    assert p.unplaced[0].reason.endswith("free in the next 1 days")


def test_additions_only_and_fixed_blocks_untouched() -> None:
    blocks = [
        fixed(NY, 2027, 1, 31, "13:00", "14:00", "pinned thing", pinned=True),
        fixed(NY, 2027, 1, 31, "16:00", "17:00", "committed"),
    ]
    before = list(blocks)
    p = run([task(1, 120), task(2, 60)], blocks)
    assert blocks == before
    ids = {b.task_id for b in p.adds}
    assert ids == {1, 2}
    # task 1 is split around the committed blocks; the invariants (inside run) prove gaps >= 10 min
    assert len([b for b in p.adds if b.task_id == 1]) >= 2


def test_ten_minute_transition_around_fixed_block() -> None:
    blocks = [fixed(NY, 2027, 1, 31, "13:00", "14:00", "x")]
    p = run([task(1, 30)], blocks, buffer=1.0)
    # 12:00-12:30 fits before 13:00 minus 10 min transition
    assert utc_to_local(p.adds[0].end_utc, NY) == datetime(2027, 1, 31, 12, 30)
    p2 = run([task(1, 55)], blocks, buffer=1.0)  # 12:00-12:55 would eat the transition: goes after the block
    assert utc_to_local(p2.adds[0].start_utc, NY) == datetime(2027, 1, 31, 14, 10)


def test_quiet_hours_and_unavailable_windows_remove_time() -> None:
    wins = avail("07:00", "23:00") + avail("12:00", "18:00", kind="unavailable")
    p = run([task(1, 120), task(2, 120), task(3, 120)], availability=wins, buffer=1.0)
    for b in p.adds:
        s, e = utc_to_local(b.start_utc, NY), utc_to_local(b.end_utc, NY)
        assert not (s.hour >= 12 and s.hour < 18 and s.date() == e.date())
        assert s.time() >= datetime(2027, 1, 1, 8).time()
        assert e.time() <= datetime(2027, 1, 1, 21, 30).time() or e.date() > s.date()


def test_energy_high_prefers_focus_high_low_prefers_focus_low() -> None:
    wins = (
        avail("08:00", "09:00", kind="work")
        + avail("09:00", "11:00", kind="focus_high")
        + avail("13:00", "15:00", kind="focus_low")
    )
    now = local_utc(NY, 2027, 1, 31, 0, 0)
    high = run([task(1, 60, energy="high")], availability=wins, buffer=1.0, now=now).adds[0]
    assert utc_to_local(high.start_utc, NY).time().hour == 9
    low = run([task(1, 60, energy="low")], availability=wins, buffer=1.0, now=now).adds[0]
    assert utc_to_local(low.start_utc, NY).time().hour == 13
    plain = run([task(1, 60)], availability=wins, buffer=1.0, now=now).adds[0]
    assert utc_to_local(plain.start_utc, NY).time().hour == 8


def test_overlapping_windows_resolve_to_focus_kind() -> None:
    wins = avail("08:00", "12:00", kind="work") + avail("09:00", "10:00", kind="focus_high")
    now = local_utc(NY, 2027, 1, 31, 0, 0)
    p = run([task(1, 30, energy="high")], availability=wins, buffer=1.0, now=now)
    assert utc_to_local(p.adds[0].start_utc, NY).hour == 9


def test_single_block_preferred_over_split_when_possible() -> None:
    wins = avail("08:00", "08:30") + avail("10:00", "12:00")
    p = run([task(1, 60)], availability=wins, buffer=1.0, now=local_utc(NY, 2027, 1, 31, 0, 0))
    assert len(p.adds) == 1 and utc_to_local(p.adds[0].start_utc, NY).hour == 10


def test_long_task_is_split_into_bounded_blocks_per_day() -> None:
    p = run([task(1, 400)], buffer=1.0, now=local_utc(NY, 2027, 1, 31, 0, 0), quiet=None)
    assert all(minutes(b) <= pl.MAX_CHUNK_MIN for b in p.adds)
    assert sum(minutes(b) for b in p.adds) == 400
    assert len(local_days(p)) >= 3  # 180 min per task per day


def test_cap_override_halves_the_day() -> None:
    day = date(2027, 2, 1)
    ov = [CapacityOverride(day, day, 0.5)]
    tasks = [task(i, 60, due_date=day) for i in (1, 2, 3, 4)]
    p = run(tasks, buffer=1.0, overrides=ov, now=local_utc(NY, 2027, 1, 31, 20, 30))
    assert sum(minutes(b) for b in p.adds) <= 150
    assert len(p.unplaced) >= 2


def test_committed_load_counts_against_cap() -> None:
    day = date(2027, 2, 1)
    p = run([task(1, 100, due_date=day)], buffer=1.0, committed_load={day: 250}, now=local_utc(NY, 2027, 1, 31, 20, 30))
    assert not p.adds and p.unplaced


def test_dependencies_prerequisite_first_scenario_18() -> None:
    budget = task(1, 120, title="budget from Sam", due_date=date(2027, 2, 10))
    grant = task(2, 180, title="submit grant", due_date=date(2027, 2, 12), depends_on=(1,))
    p = run([grant, budget])
    assert not p.unplaced and not p.conflicts
    assert max(b.end_utc for b in p.adds if b.task_id == 1) <= min(b.start_utc for b in p.adds if b.task_id == 2)


def test_dependency_forced_infeasible_is_flagged_not_placed() -> None:
    now = local_utc(NY, 2026, 12, 14, 9, 0)  # Monday
    budget = task(1, 480, title="budget from Sam")
    grant = task(2, 60, title="submit grant", due_date=date(2026, 12, 15), depends_on=(1,))
    p = run([budget, grant], now=now)
    assert {b.task_id for b in p.adds} == {1}
    assert (
        "prerequisite 'budget from Sam' ends" in p.unplaced[0].reason and "due date 2026-12-15" in p.unplaced[0].reason
    )
    assert any(c.kind == "dependency_due_before_prerequisite" for c in p.conflicts)


def test_due_inversion_between_tasks_is_a_conflict() -> None:
    a = task(1, 60, title="a", due_date=date(2027, 2, 10))
    b = task(2, 60, title="b", due_date=date(2027, 2, 5), depends_on=(1,))
    p = run([a, b])
    assert any(c.kind == "dependency_due_before_prerequisite" for c in p.conflicts)
    assert not p.unplaced  # both fit; the inversion is reported, not hidden


def test_unplaced_prerequisite_blocks_dependents() -> None:
    a = task(1, 400, title="big", due_date=date(2027, 2, 1))  # cannot fit tomorrow
    b = task(2, 30, title="after big", depends_on=(1,))
    p = run([a, b])
    assert {u.task_id for u in p.unplaced} == {1, 2}
    assert "waits for 'big', which could not be placed" in next(u for u in p.unplaced if u.task_id == 2).reason


def test_cycles_are_conflicts_not_crashes() -> None:
    tasks = [task(1, 30, depends_on=(2,)), task(2, 30, depends_on=(1,)), task(3, 30, depends_on=(1,)), task(4, 30)]
    p = run(tasks)
    assert {b.task_id for b in p.adds} == {4}
    assert {u.task_id for u in p.unplaced} == {1, 2, 3}
    assert any(c.kind == "dependency_cycle" and c.ids == (1, 2) for c in p.conflicts)
    selfdep = run([task(1, 30, depends_on=(1,))])
    assert selfdep.unplaced and not selfdep.adds


def test_dependencies_on_unknown_tasks_are_ignored() -> None:
    p = run([task(1, 30, depends_on=(99,))])
    assert len(p.adds) == 1


def test_ordering_due_date_then_priority_then_created() -> None:
    wins = avail("09:00", "12:00")
    now = local_utc(NY, 2027, 1, 31, 0, 0)
    tasks = [
        task(1, 30, due_date=date(2027, 2, 3), priority=3),
        task(2, 30, due_date=date(2027, 2, 2), priority=3),
        task(3, 30, due_date=date(2027, 2, 2), priority=1),
        task(4, 30, due_date=date(2027, 2, 2), priority=1, created_utc=5),
        task(5, 30),
    ]
    p = run(tasks, availability=wins, buffer=1.0, now=now)
    order = [b.task_id for b in p.adds]
    assert order == [3, 4, 2, 1, 5]


def test_deterministic_and_does_not_mutate_inputs() -> None:
    tasks = [task(i, 20 + i * 7, energy="high" if i % 2 else None) for i in range(1, 9)]
    blocks = [fixed(NY, 2027, 2, 1, "10:00", "11:00", "x")]
    snap = (list(tasks), list(blocks))
    a = run(tasks, blocks)
    b = run(tasks, blocks)
    assert a == b and (tasks, blocks) == snap


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="aware"):
        pl.place([], [], [], 300, 1.3, now=datetime(2027, 1, 1), tz=NY)


def test_row_adapters(conn) -> None:  # type: ignore[no-untyped-def]
    from planner_helpers import add_block, add_task

    from momentum.db import repo

    t = add_task(conn)
    add_block(conn, t, local_utc(NY, 2027, 2, 1, 9), local_utc(NY, 2027, 2, 1, 10), title="a", pinned=1)
    add_block(conn, t, local_utc(NY, 2027, 2, 1, 11), local_utc(NY, 2027, 2, 1, 12), status="slipped")
    repo.insert_availability(conn, weekday=0, start_local="09:00", end_local="12:00", kind="focus_high")
    blocks = pl.fixed_blocks_from_rows(repo.list_time_blocks(conn))
    assert blocks == [FixedBlock(local_utc(NY, 2027, 2, 1, 9), local_utc(NY, 2027, 2, 1, 10), "a", True)]
    wins = pl.availability_from_rows(repo.list_availability(conn))
    assert wins[0] == AvailabilityWindow(
        0, datetime(2000, 1, 1, 9).time(), datetime(2000, 1, 1, 12).time(), "focus_high", None
    )


# --------------------------------------------------------------------------- DST


def test_dst_spring_forward_window_is_three_real_hours() -> None:
    # 2027-03-14 (Sunday) in New York: 01:00 EST .. 05:00 EDT is 180 real minutes, not 240.
    wins = avail("01:00", "05:00", weekdays=[6])
    now = local_utc(NY, 2027, 3, 13, 20, 0)
    p = run([task(1, 120)], availability=wins, buffer=1.0, now=now, quiet=None)
    block = p.adds[0]
    assert minutes(block) == 120  # exact UTC length across the change
    assert utc_to_local(block.start_utc, NY) == datetime(2027, 3, 14, 1, 0)
    assert utc_to_local(block.end_utc, NY) == datetime(2027, 3, 14, 4, 0)  # 3 h of wall clock
    # 175 min only fits in a 240 min window: with the true 180 min window it must be unplaced
    short = run([task(2, 175)], availability=wins, buffer=1.0, now=now, quiet=None)
    assert short.unplaced and "2.8 h free" in short.unplaced[0].reason


def test_dst_no_block_in_the_nonexistent_hour() -> None:
    wins = avail("00:00", "23:55", weekdays=[6])  # whole day
    now = local_utc(NY, 2027, 3, 13, 20, 0)
    tasks = [task(i, 90) for i in range(1, 7)]
    p = run(tasks, availability=wins, buffer=1.0, now=now, quiet=None, cap=1000)
    assert p.adds
    for b in p.adds:
        for instant in (b.start_utc, b.end_utc):
            local = utc_to_local(instant, NY)
            again = local_to_utc(local, NY)
            assert not again.dst_adjusted and again.utc == instant
            assert not (datetime(2027, 3, 14, 2, 0) <= local < datetime(2027, 3, 14, 3, 0))


def test_dst_window_starting_inside_the_gap_shifts_forward() -> None:
    wins = avail("02:30", "04:00", weekdays=[6])
    now = local_utc(NY, 2027, 3, 13, 20, 0)
    p = run([task(1, 30)], availability=wins, buffer=1.0, now=now, quiet=None)
    assert utc_to_local(p.adds[0].start_utc, NY) == datetime(2027, 3, 14, 3, 30)


def test_dst_fall_back_window_is_four_real_hours() -> None:
    tz = "Europe/London"
    # 2027-10-31 (Sunday): 00:00 BST .. 03:00 GMT is 240 real minutes.
    wins = avail("00:00", "03:00", weekdays=[6])
    now = local_utc(tz, 2027, 10, 30, 18, 0)
    p = run([task(1, 175)], availability=wins, buffer=1.0, now=now, tz=tz, quiet=None)
    assert not p.unplaced and sum(minutes(b) for b in p.adds) == 175
    last = max(p.adds, key=lambda b: b.end_utc)
    assert last.end_utc <= local_utc(tz, 2027, 10, 31, 3, 0)


def test_window_in_another_zone_uses_its_own_zone() -> None:
    wins = avail("09:00", "10:00", weekdays=[0], tz="Asia/Kolkata")
    now = datetime(2027, 1, 31, 0, 0, tzinfo=local_utc(NY, 2027, 1, 31).tzinfo)
    p = run([task(1, 30)], availability=wins, buffer=1.0, now=now, quiet=None)
    assert p.adds[0].tz == "Asia/Kolkata"
    assert utc_to_local(p.adds[0].start_utc, "Asia/Kolkata") == datetime(2027, 2, 1, 9, 0)
