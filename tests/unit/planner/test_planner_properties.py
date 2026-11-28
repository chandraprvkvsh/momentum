"""Property tests (hypothesis, 1,000 examples each): random tasks, calendars, zones and DST edges.

Deadline-free settings: tasks carry no due dates, so every task is either fully placed or unplaced.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from planner_helpers import check_invariants

from momentum.interfaces import AvailabilityWindow, FixedBlock, PlanTask
from momentum.planner import placement as pl
from momentum.planner.capacity import CapacityOverride
from momentum.planner.replan import OPTIONS, drop_allowed, gate_option
from momentum.timeutil.zones import local_to_utc, utc_to_local

ZONES = ["America/New_York", "Europe/London", "Australia/Sydney", "Asia/Kolkata", "America/Los_Angeles"]
# Days around DST changes in 2027 plus ordinary days.
BASE_DATES = [datetime(2027, 3, 13), datetime(2027, 3, 14), datetime(2027, 3, 27), datetime(2027, 10, 30)]
BASE_DATES += [datetime(2027, 11, 6), datetime(2027, 4, 3), datetime(2027, 2, 1), datetime(2027, 6, 15)]
QUIETS = [("21:30", "08:00"), ("22:00", "06:00"), ("12:00", "13:00"), None]

SETTINGS = settings(
    max_examples=1000,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much],
)


@st.composite
def task_sets(draw: st.DrawFn) -> list[PlanTask]:
    n = draw(st.integers(0, 10))
    tasks = []
    for i in range(1, n + 1):
        acyclic = draw(st.sampled_from([True, True, True, True, False]))  # mostly acyclic, sometimes cycles
        deps = draw(st.lists(st.integers(1, max(i - 1, 1) if acyclic else max(n, 1)), max_size=3, unique=True))
        deps = [d for d in deps if d < i] if acyclic else deps
        tasks.append(
            PlanTask(
                id=i,
                title=f"t{i}",
                estimate_min=draw(st.one_of(st.integers(5, 90), st.integers(5, 480))),
                energy=draw(st.sampled_from([None, "low", "medium", "high"])),
                priority=draw(st.integers(1, 3)),
                depends_on=tuple(d for d in deps if d != i or draw(st.booleans())),
                created_utc=draw(st.integers(0, 50)),
            )
        )
    return tasks


@st.composite
def windows(draw: st.DrawFn) -> list[AvailabilityWindow]:
    out: list[AvailabilityWindow] = []
    if draw(st.sampled_from([True, True, True, True, False])):  # usually a baseline working day exists
        out = [AvailabilityWindow(d, time(8, 0), time(20, 0), "work", None) for d in range(7)]
    for _ in range(draw(st.integers(0, 10))):
        start = draw(st.integers(0, 23 * 4)) * 15
        end = start + draw(st.integers(1, 12 * 4)) * 15
        kind = draw(st.sampled_from(["work", "work", "focus_high", "focus_low", "quiet", "unavailable"]))
        end = min(end, 24 * 60 - 1)
        if end <= start:
            continue
        out.append(
            AvailabilityWindow(
                draw(st.integers(0, 6)), time(start // 60, start % 60), time(end // 60, end % 60), kind, None
            )
        )
    return out


@given(
    tasks=task_sets(),
    wins=windows(),
    tz=st.sampled_from(ZONES),
    base=st.sampled_from(BASE_DATES),
    hour=st.integers(0, 23),
    cap=st.integers(30, 600),
    buffer=st.floats(1.0, 2.0),
    factors=st.lists(st.floats(0.2, 1.0), max_size=2),
    quiet=st.sampled_from(QUIETS),
    horizon=st.integers(1, 8),
    block_specs=st.lists(st.tuples(st.integers(0, 8 * 24 * 60), st.integers(15, 600), st.booleans()), max_size=8),
)
@SETTINGS
def test_placement_invariants(tasks, wins, tz, base, hour, cap, buffer, factors, quiet, horizon, block_specs) -> None:  # type: ignore[no-untyped-def]
    now = local_to_utc(base.replace(hour=hour), tz).utc
    day0 = utc_to_local(now, tz).date()
    overrides = [
        CapacityOverride(day0 + timedelta(days=i * 2), day0 + timedelta(days=i * 2 + 2), f)
        for i, f in enumerate(factors)
    ]
    fixed = [
        FixedBlock(now + timedelta(minutes=m), now + timedelta(minutes=m + d), "f", pin) for m, d, pin in block_specs
    ]
    snapshot = (repr(tasks), repr(fixed), repr(wins))

    def go() -> object:
        return pl.place(tasks, fixed, wins, cap, buffer, horizon, now=now, tz=tz, overrides=overrides, quiet=quiet)

    proposal = go()
    check_invariants(proposal, tasks, fixed, cap=cap, buffer=buffer, tz=tz, now=now, overrides=overrides, quiet=quiet)
    assert go() == proposal  # deterministic
    assert (repr(tasks), repr(fixed), repr(wins)) == snapshot  # inputs untouched
    for add in proposal.adds:  # additions only: never equal to or inside a fixed block
        assert all(not (add.start_utc < f.end_utc and f.start_utc < add.end_utc) for f in fixed)
    for window in wins:  # no placement during an unavailable/quiet window
        if window.kind in ("quiet", "unavailable"):
            for add in proposal.adds:
                local = utc_to_local(add.start_utc, tz)
                if local.weekday() == window.weekday:
                    assert not (window.start <= local.time() < window.end)


@given(
    option=st.sampled_from(OPTIONS),
    slips=st.integers(0, 10),
    unwanted=st.booleans(),
)
@SETTINGS
def test_drop_gate_property(option: str, slips: int, unwanted: bool) -> None:
    chosen, converted = gate_option(option, slips=slips, unwanted=unwanted)
    if chosen == "drop":
        assert slips >= 3 and unwanted and not converted and option == "drop"
        assert drop_allowed(slips, unwanted)
    if option == "drop" and not (slips >= 3 and unwanted):
        assert chosen == "shrink" and converted
    if option != "drop":
        assert chosen == option and not converted
