"""The pure balance core: week boundaries, counts against targets, summary, suggestions, early warning, copy lint."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from momentum._core.timeutil.zones import utc_to_local

from momentum.balance import core
from momentum.balance.model import DEFAULT_TARGETS, METRICS, Observation, Target
from momentum.balance.week import week_of
from momentum.daemon import copy as dcopy
from momentum.web import copy as wcopy

TZ = "Europe/London"
FRI = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)  # a Friday


def targets(**over: int) -> dict[str, Target]:
    out = dict(DEFAULT_TARGETS)
    for key, value in over.items():
        out[key] = Target(**{**out[key].__dict__, "target": value})
    return out


def rows_for(
    now: datetime, obs: list[Observation], tgt: dict[str, Target] | None = None, tz: str = TZ
) -> list[core.Row]:
    week = week_of(now, tz)
    today = utc_to_local(now, tz).date()
    return core.build_rows(tgt or DEFAULT_TARGETS, obs, week, today)


def lint_clean(text: str) -> None:
    dcopy.assert_clean_strict(text)
    wcopy.assert_clean(text)


# ------------------------------------------------------------------ week boundaries


def test_week_runs_monday_to_sunday_in_the_local_zone() -> None:
    week = week_of(FRI, TZ)
    assert (week.start, week.end) == (date(2026, 11, 23), date(2026, 11, 29))
    assert week.days_left(date(2026, 11, 27)) == 3  # Fri, Sat, Sun
    assert week.days_left(date(2026, 11, 29)) == 1
    assert week.days_left(date(2026, 11, 30)) == 0


def test_sunday_late_utc_is_monday_in_a_zone_ahead_of_utc() -> None:
    now = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)  # Sunday 20:00 UTC = Monday 05:00 in Tokyo
    assert week_of(now, "Asia/Tokyo").start == date(2026, 11, 30)
    assert week_of(now, "UTC").start == date(2026, 11, 23)
    assert week_of(now, "America/Los_Angeles").start == date(2026, 11, 23)


def test_week_utc_bounds_follow_dst() -> None:
    week = week_of(datetime(2027, 3, 26, 12, 0, tzinfo=UTC), TZ)  # clocks go forward on Sun 28 Mar
    assert week.start == date(2027, 3, 22)
    assert week.end_utc - week.start_utc == timedelta(days=7) - timedelta(hours=1)
    autumn = week_of(datetime(2026, 10, 21, 12, 0, tzinfo=UTC), TZ)  # clocks go back on Sun 25 Oct
    assert autumn.end_utc - autumn.start_utc == timedelta(days=7, hours=1)


@given(
    st.datetimes(min_value=datetime(2020, 1, 1), max_value=datetime(2035, 1, 1)),
    st.sampled_from(
        ["UTC", "Europe/London", "America/New_York", "Asia/Kolkata", "Pacific/Auckland", "America/Sao_Paulo"]
    ),
)
@settings(max_examples=150, deadline=None)
def test_week_always_contains_now_and_is_seven_days(naive: datetime, tz: str) -> None:
    now = naive.replace(tzinfo=UTC)
    week = week_of(now, tz)
    assert week.start.weekday() == 0 and (week.end - week.start).days == 6
    assert week.start_utc <= now < week.end_utc
    today = utc_to_local(now, tz).date()
    assert 1 <= week.days_left(today) <= 7


# ------------------------------------------------------------------ counts against targets


def test_a_row_reads_as_a_plain_count_with_days_left() -> None:
    rows = rows_for(FRI, [Observation("quality_time", "manual", days=("2026-11-24",))])
    row = next(r for r in rows if r.metric == "quality_time")
    assert row.sentence == "Relationship time: 1 of 2, 3 days left"
    assert row.done == 1 and row.target == 2 and not row.met


def test_planned_blocks_are_shown_separately_and_never_counted_as_done() -> None:
    rows = rows_for(FRI, [Observation("quality_time", "calendar", count=0, planned=1)])
    row = next(r for r in rows if r.metric == "quality_time")
    assert row.sentence == "Relationship time: 0 of 2, 1 more planned, 3 days left"
    assert row.done == 0 and row.planned == 1


def test_a_met_target_and_the_last_day_wording() -> None:
    sunday = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    rows = rows_for(sunday, [Observation("exercise", "manual", days=("2026-11-23", "2026-11-25", "2026-11-27"))])
    row = next(r for r in rows if r.metric == "exercise")
    assert row.met and row.sentence == "Exercise sessions: 3 of 3, reached, 1 day left"


def test_days_are_a_set_so_two_sources_for_one_day_count_once() -> None:
    obs = [
        Observation("exercise", "manual", days=("2026-11-24", "2026-11-25")),
        Observation("exercise", "vitalis", days=("2026-11-25", "2026-11-26")),
    ]
    row = next(r for r in rows_for(FRI, obs) if r.metric == "exercise")
    assert row.done == 3


def test_an_unavailable_only_source_says_why_and_never_a_number() -> None:
    obs = [Observation("outreach", "work summary", reason="turned off in this app")]
    row = next(r for r in rows_for(FRI, obs) if r.metric == "outreach")
    assert row.done is None
    assert row.sentence == "Outreach sent: unavailable: work summary: turned off in this app"


def test_one_unavailable_source_next_to_a_good_one_is_a_partial_note() -> None:
    obs = [
        Observation("exercise", "manual", days=("2026-11-24",)),
        Observation("exercise", "vitalis", reason="database file not found"),
    ]
    row = next(r for r in rows_for(FRI, obs) if r.metric == "exercise")
    assert row.done == 1 and row.note == "partial: vitalis unavailable: database file not found"


def test_a_metric_with_no_observation_at_all_is_unavailable() -> None:
    row = next(r for r in rows_for(FRI, []) if r.metric == "deep_work")
    assert row.done is None and "unavailable" in row.sentence


def test_a_target_of_zero_hides_the_metric() -> None:
    rows = rows_for(FRI, [], targets(outreach=0))
    assert "outreach" not in {r.metric for r in rows}


def test_empty_data_is_all_zero_counts_not_errors() -> None:
    obs = [Observation(m.key, "manual", count=0, days=()) for m in METRICS]
    rows = rows_for(FRI, obs)
    assert all(r.done == 0 for r in rows)
    lint_clean(core.weekly_summary(rows, week_of(FRI, TZ)))


# ------------------------------------------------------------------ summary and early warning


def zero_obs() -> list[Observation]:
    return [Observation(m.key, "manual", days=(), count=0, logged_days=()) for m in METRICS]


def test_summary_is_calm_facts_with_no_grade() -> None:
    obs = [o for o in zero_obs() if o.metric != "exercise"] + [
        Observation("exercise", "manual", days=("2026-11-23", "2026-11-25", "2026-11-27"))
    ]
    text = core.weekly_summary(rows_for(FRI, obs), week_of(FRI, TZ))
    assert text.startswith("Week of 2026-11-23 to 2026-11-29.")
    assert "Reached: Exercise sessions." in text and "Still open:" in text
    lint_clean(text)
    assert not any(ch.isdigit() and "%" in text for ch in text)


def late_week_rows(*, exercise: int = 0, relationship: int = 0, planned: int = 0) -> list[core.Row]:
    obs = [o for o in zero_obs() if o.metric not in ("exercise", "quality_time")]
    obs.append(Observation("exercise", "manual", days=tuple(f"2026-11-2{n}" for n in range(3, 3 + exercise))))
    obs.append(
        Observation(
            "quality_time", "manual", days=tuple(f"2026-11-2{n}" for n in range(3, 3 + relationship)), planned=planned
        )
    )
    return rows_for(FRI, obs)


def test_three_stacked_signals_give_one_calm_early_warning() -> None:
    warn = core.early_warning(late_week_rows(), deadline_days=(5,), week=week_of(FRI, TZ), today=date(2026, 11, 27))
    assert warn is not None
    assert warn.signals == ("exercise", "relationship", "deadline")
    assert "exercise sessions 0 of 3" in warn.text and "a deadline in 5 days" in warn.text
    assert "nothing is booked unless you confirm" in warn.text
    lint_clean(warn.text)


def test_two_signals_are_not_enough() -> None:
    assert (
        core.early_warning(late_week_rows(), deadline_days=(), week=week_of(FRI, TZ), today=date(2026, 11, 27)) is None
    )


def test_early_in_the_week_exercise_zero_is_not_a_signal() -> None:
    monday = datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    rows = rows_for(monday, zero_obs())
    assert core.early_warning(rows, deadline_days=(2,), week=week_of(monday, TZ), today=date(2026, 11, 23)) is None


def test_a_planned_block_means_no_signal_for_that_area() -> None:
    rows = late_week_rows(planned=1)
    assert core.early_warning(rows, deadline_days=(5,), week=week_of(FRI, TZ), today=date(2026, 11, 27)) is None


def test_a_deadline_beyond_seven_days_is_not_a_signal() -> None:
    assert (
        core.early_warning(late_week_rows(), deadline_days=(8,), week=week_of(FRI, TZ), today=date(2026, 11, 27))
        is None
    )


def test_sleep_signal_needs_logged_nights_so_no_data_is_not_read_as_short_sleep() -> None:
    obs = [o for o in zero_obs() if o.metric not in ("exercise", "sleep")]
    obs.append(Observation("sleep", "manual", days=(), logged_days=("2026-11-24", "2026-11-25")))
    obs.append(Observation("exercise", "manual", days=()))
    rows = rows_for(FRI, obs, targets(quality_time=0))
    warn = core.early_warning(rows, deadline_days=(3,), week=week_of(FRI, TZ), today=date(2026, 11, 27))
    assert warn is not None and warn.signals == ("exercise", "sleep", "deadline")
    no_nights = [o for o in obs if o.metric != "sleep"] + [Observation("sleep", "manual", days=(), logged_days=())]
    assert (
        core.early_warning(
            rows_for(FRI, no_nights, targets(quality_time=0)),
            deadline_days=(3,),
            week=week_of(FRI, TZ),
            today=date(2026, 11, 27),
        )
        is None
    )


def test_unavailable_rows_never_raise_a_signal() -> None:
    rows = rows_for(FRI, [])  # nothing known
    assert core.early_warning(rows, deadline_days=(1,), week=week_of(FRI, TZ), today=date(2026, 11, 27)) is None


@pytest.mark.parametrize(
    "days,phrase", [(0, "a deadline today"), (1, "a deadline tomorrow"), (7, "a deadline in 7 days")]
)
def test_deadline_phrases(days: int, phrase: str) -> None:
    warn = core.early_warning(late_week_rows(), deadline_days=(days,), week=week_of(FRI, TZ), today=date(2026, 11, 27))
    assert warn is not None and phrase in warn.text


@given(
    done=st.lists(st.integers(0, 9), min_size=len(METRICS), max_size=len(METRICS)),
    planned=st.integers(0, 3),
    deadlines=st.lists(st.integers(0, 30), max_size=4),
    offset=st.integers(0, 6),
)
@settings(max_examples=120, deadline=None)
def test_generated_text_always_passes_copy_lint(
    done: list[int], planned: int, deadlines: list[int], offset: int
) -> None:
    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC) + timedelta(days=offset)
    obs = [Observation(m.key, "manual", count=n, planned=planned) for m, n in zip(METRICS, done, strict=True)]
    obs.append(
        Observation("sleep", "manual", days=("2026-11-24", "2026-11-25"), logged_days=("2026-11-24", "2026-11-25"))
    )
    week, today = week_of(now, TZ), utc_to_local(now, TZ).date()
    rows = core.build_rows(DEFAULT_TARGETS, obs, week, today)
    for row in rows:
        lint_clean(row.sentence)
    lint_clean(core.weekly_summary(rows, week))
    warn = core.early_warning(rows, deadline_days=tuple(deadlines), week=week, today=today)
    if warn:
        lint_clean(warn.text)


# ------------------------------------------------------------------ protected-block suggestions


def sugg(
    now: datetime = FRI,
    busy: list[tuple[int, int]] | None = None,
    tz: str = TZ,
    quiet: tuple[str, str] | None = ("21:30", "08:00"),
    tgt: dict[str, Target] | None = None,
) -> list[core.Suggestion]:
    tgt = tgt or DEFAULT_TARGETS
    rows = rows_for(now, zero_obs(), tgt, tz)
    return core.suggest_blocks(rows, tgt, week_of(now, tz), now, tz, busy or [], quiet)


def test_suggestions_are_free_slots_in_the_owners_windows_and_never_in_the_past() -> None:
    out = sugg()
    assert out, "an empty calendar must produce suggestions"
    now_s = int(FRI.timestamp())
    for s in out:
        assert s.start_utc >= now_s and s.end_utc > s.start_utc
        local = utc_to_local(datetime.fromtimestamp(s.start_utc, UTC), TZ)
        target = DEFAULT_TARGETS[s.metric]
        assert target.window_start <= local.strftime("%H:%M") < target.window_end
        assert local.weekday() in target.weekdays
        assert s.end_utc - s.start_utc == target.block_min * 60
    lint_clean(" ".join(s.sentence for s in out))


def test_suggestions_avoid_busy_blocks_with_a_buffer_and_each_other() -> None:
    first = sugg()
    busy = [(s.start_utc, s.end_utc) for s in first]
    again = sugg(busy=busy)
    for s in again:
        for b_start, b_end in busy:
            assert s.end_utc + 600 <= b_start or s.start_utc >= b_end + 600
    spans = sorted((s.start_utc, s.end_utc) for s in first)
    assert all(a_end <= b_start for (_, a_end), (b_start, _) in itertools.pairwise(spans))


def test_quiet_hours_are_respected() -> None:
    tgt = dict(DEFAULT_TARGETS)
    tgt["quality_time"] = Target(**{**tgt["quality_time"].__dict__, "window_start": "20:00", "window_end": "23:00"})
    for s in sugg(tgt=tgt, quiet=("21:30", "08:00")):
        if s.metric == "quality_time":
            end_local = utc_to_local(datetime.fromtimestamp(s.end_utc, UTC), TZ).strftime("%H:%M")
            assert end_local <= "21:30"


def test_a_met_or_fully_planned_area_gets_no_suggestion() -> None:
    obs = [o for o in zero_obs() if o.metric != "quality_time"] + [
        Observation("quality_time", "manual", days=("2026-11-23", "2026-11-24"))
    ]
    rows = rows_for(FRI, obs)
    out = core.suggest_blocks(rows, DEFAULT_TARGETS, week_of(FRI, TZ), FRI, TZ, [], None)
    assert "quality_time" not in {s.metric for s in out}


def test_no_suggestions_when_the_week_is_over_or_nothing_fits() -> None:
    sunday_night = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)
    assert sugg(now=sunday_night) == []
    everything = [(int(FRI.timestamp()), int(FRI.timestamp()) + 8 * 86400)]
    assert sugg(busy=everything) == []


def test_suggestion_across_the_spring_dst_change_has_the_right_length_and_wall_time() -> None:
    now = datetime(2027, 3, 27, 6, 0, tzinfo=UTC)  # Saturday before the Sunday change
    tgt = dict(DEFAULT_TARGETS)
    tgt["quality_time"] = Target(
        **{
            **tgt["quality_time"].__dict__,
            "weekdays": (6,),
            "window_start": "00:30",
            "window_end": "04:00",
            "block_min": 90,
        }
    )
    out = [s for s in sugg(now=now, tgt=tgt, quiet=None) if s.metric == "quality_time"]
    for s in out:
        assert s.end_utc - s.start_utc == 90 * 60
        assert s.start_local[:10] == "2027-03-28" and not ("01:00" <= s.start_local[11:16] < "02:00")


@given(st.integers(0, 7 * 24), st.sampled_from(["UTC", "Europe/London", "Asia/Kolkata", "Pacific/Auckland"]))
@settings(max_examples=60, deadline=None)
def test_suggestions_never_overlap_busy_or_leave_the_week(hours: int, tz: str) -> None:
    now = datetime(2026, 11, 23, 0, 0, tzinfo=UTC) + timedelta(hours=hours)
    week = week_of(now, tz)
    busy = [(int(now.timestamp()) + 5 * 3600, int(now.timestamp()) + 9 * 3600)]
    out = sugg(now=now, busy=busy, tz=tz)
    for s in out:
        assert s.start_utc >= int(now.timestamp()) and s.end_utc <= int(week.end_utc.timestamp())
        assert s.end_utc <= busy[0][0] or s.start_utc >= busy[0][1]
