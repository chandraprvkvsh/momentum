"""RecurSpec <-> RRULE, occurrence materialisation, DST and zone-change scenarios."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from momentum.interfaces import Prefs
from momentum.timeutil import recurrence as rec
from momentum.timeutil.recurrence import RecurSpec, RecurSpecError
from momentum.timeutil.zones import utc_to_local


def Z(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def take(rule: str, dtstart: str, tz: str, n: int, after: datetime | None = None) -> list[rec.Occurrence]:
    out = []
    for occ in rec.occurrences(rule, dtstart, tz, after_utc=after):
        out.append(occ)
        if len(out) == n:
            break
    return out


# ------------------------------------------------------------------ spec <-> rrule
def test_spec_to_rrule_forms() -> None:
    assert rec.spec_to_rrule(RecurSpec(freq="daily")) == "FREQ=DAILY"
    assert (
        rec.spec_to_rrule(RecurSpec(freq="weekly", interval=2, byweekday=("TU",))) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU"
    )
    assert rec.spec_to_rrule(RecurSpec(freq="weekly", byweekday=("MO", "WE", "FR"))) == "FREQ=WEEKLY;BYDAY=MO,WE,FR"
    assert rec.spec_to_rrule(RecurSpec(freq="monthly", bymonthday=-1)) == "FREQ=MONTHLY;BYMONTHDAY=-1"
    assert rec.spec_to_rrule(RecurSpec(freq="daily", until="2027-12-31")) == "FREQ=DAILY;UNTIL=20271231T235959"
    assert rec.spec_to_rrule(RecurSpec(freq="daily", count=5)) == "FREQ=DAILY;COUNT=5"


@pytest.mark.parametrize(
    "spec",
    [
        RecurSpec(freq="hourly"),  # type: ignore[arg-type]
        RecurSpec(freq="daily", interval=0),
        RecurSpec(freq="daily", interval=1000),
        RecurSpec(freq="weekly", byweekday=("XX",)),
        RecurSpec(freq="monthly", bymonthday=0),
        RecurSpec(freq="monthly", bymonthday=32),
        RecurSpec(freq="monthly", bymonthday=-2),
        RecurSpec(freq="daily", until="soon"),
        RecurSpec(freq="daily", count=0),
        RecurSpec(freq="daily", until="2027-01-01", count=3),
        RecurSpec(freq="daily", time="7pm"),
        RecurSpec(freq="daily", tz="Nope/Nope"),
        RecurSpec(freq="daily", bymonthday=5),
        RecurSpec(freq="weekly", bymonthday=5),
        RecurSpec(freq="monthly", byweekday=("MO",)),
    ],
)
def test_invalid_specs_rejected(spec: RecurSpec) -> None:
    with pytest.raises(RecurSpecError):
        rec.spec_to_rrule(spec)


def test_rrule_round_trip() -> None:
    specs = [
        RecurSpec(freq="weekly", interval=2, byweekday=("TU",)),
        RecurSpec(freq="monthly", bymonthday=-1),
        RecurSpec(freq="monthly", bymonthday=31),
        RecurSpec(freq="daily", until="2027-12-31"),
        RecurSpec(freq="weekly", byweekday=("MO", "FR"), count=10),
        RecurSpec(freq="daily"),
    ]
    for spec in specs:
        text = rec.spec_to_rrule(spec)
        assert rec.rrule_to_spec(text) == spec, text


def test_rrule_to_spec_with_dtstart_and_tz() -> None:
    spec = rec.rrule_to_spec("FREQ=DAILY", dtstart_local="2027-01-01T19:00", tz="Europe/Berlin")
    assert spec.time == "19:00" and spec.tz == "Europe/Berlin"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "FREQ=YEARLY",
        "FREQ=DAILY;BYHOUR=3",
        "INTERVAL=2",
        "FREQ=DAILY;INTERVAL=x",
        "FREQ=DAILY;UNTIL=nonsense",
        "garbage",
        "FREQ=DAILY;FREQ=WEEKLY",
        "FREQ=DAILY;COUNT=abc",
        "FREQ=MONTHLY;BYMONTHDAY=3,4",
        "FREQ=DAILY;UNTIL=20271231T120000Z",
    ],
)
def test_rrule_to_spec_rejects_unsupported(bad: str) -> None:
    with pytest.raises(RecurSpecError):
        rec.rrule_to_spec(bad)


def test_rrule_until_date_only_form_is_accepted() -> None:
    assert rec.rrule_to_spec("FREQ=DAILY;UNTIL=20271231").until == "2027-12-31"


# ------------------------------------------------------------------ warnings (scenario 17)
def test_day_29_to_31_warning_suggests_last_day() -> None:
    for day in (29, 30, 31):
        w = rec.rule_warnings(rec.spec_to_rrule(RecurSpec(freq="monthly", bymonthday=day)))
        assert [x.code for x in w] == ["month_day_may_skip"]
        assert w[0].suggestion == "FREQ=MONTHLY;BYMONTHDAY=-1"
    assert rec.rule_warnings("FREQ=MONTHLY;BYMONTHDAY=28") == []
    assert rec.rule_warnings("FREQ=MONTHLY;BYMONTHDAY=-1") == []
    assert rec.rule_warnings("FREQ=DAILY") == []
    w = rec.rule_warnings("FREQ=MONTHLY;INTERVAL=2;BYMONTHDAY=31;COUNT=4")
    assert w[0].suggestion == "FREQ=MONTHLY;INTERVAL=2;BYMONTHDAY=-1;COUNT=4"


def test_scenario_17_the_31st_skips_short_months() -> None:
    rule = rec.spec_to_rrule(RecurSpec(freq="monthly", bymonthday=31))
    occ = take(rule, "2027-01-15T09:00", "Europe/Berlin", 6)
    assert [o.occurrence_key for o in occ] == [
        "2027-01-31",
        "2027-03-31",
        "2027-05-31",
        "2027-07-31",
        "2027-08-31",
        "2027-10-31",
    ]


# ------------------------------------------------------------------ scenario 15 / 16
def test_scenario_15_every_other_tuesday() -> None:
    spec = RecurSpec(freq="weekly", interval=2, byweekday=("TU",), time="19:00")
    rule = rec.spec_to_rrule(spec)
    assert rule == "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU"
    dtstart = rec.dtstart_for(spec, date(2026, 12, 1), Prefs())
    assert dtstart == "2026-12-01T19:00"
    occ = take(rule, dtstart, "America/New_York", 3)
    assert [o.occurrence_key for o in occ] == ["2026-12-01", "2026-12-15", "2026-12-29"]
    assert occ[0].utc == Z("2026-12-02T00:00")


def test_scenario_16_last_day_of_month() -> None:
    rule = rec.spec_to_rrule(RecurSpec(freq="monthly", bymonthday=-1))
    occ = take(rule, "2027-01-15T09:00", "Europe/London", 14)
    keys = [o.occurrence_key for o in occ]
    assert keys[:3] == ["2027-01-31", "2027-02-28", "2027-03-31"]
    occ = take(rule, "2028-01-15T09:00", "Europe/London", 2)
    assert occ[1].occurrence_key == "2028-02-29"


def test_dtstart_for_time_sources() -> None:
    d = date(2027, 1, 4)
    prefs = Prefs()
    assert rec.dtstart_for(RecurSpec(freq="daily", time="07:05"), d, prefs) == "2027-01-04T07:05"
    assert rec.dtstart_for(RecurSpec(freq="daily", part_of_day="evening"), d, prefs) == "2027-01-04T19:00"
    assert rec.dtstart_for(RecurSpec(freq="daily", part_of_day="tonight"), d, Prefs(part_of_day_times={})) == (
        "2027-01-04T20:00"
    )
    assert rec.dtstart_for(RecurSpec(freq="daily"), d, prefs) == "2027-01-04T09:00"


# ------------------------------------------------------------------ scenarios 10-12 (DST)
def test_scenario_10_us_spring_gap_shifted_forward() -> None:
    occ = take("FREQ=DAILY", "2027-03-12T02:30", "America/New_York", 5)
    assert [o.utc for o in occ] == [
        Z("2027-03-12T07:30"),
        Z("2027-03-13T07:30"),
        Z("2027-03-14T07:30"),
        Z("2027-03-15T06:30"),
        Z("2027-03-16T06:30"),
    ]
    assert [o.dst_adjusted for o in occ] == [False, False, True, False, False]
    assert occ[2].local == datetime(2027, 3, 14, 3, 30)
    assert occ[2].nominal_local == datetime(2027, 3, 14, 2, 30)
    assert occ[2].occurrence_key == "2027-03-14"


def test_scenario_11_eu_fall_back_fires_once() -> None:
    occ = take("FREQ=DAILY", "2027-10-29T01:30", "Europe/London", 5)
    assert [o.occurrence_key for o in occ] == ["2027-10-29", "2027-10-30", "2027-10-31", "2027-11-01", "2027-11-02"]
    day = [o for o in occ if o.occurrence_key == "2027-10-31"]
    assert len(day) == 1 and day[0].utc == Z("2027-10-31T00:30")
    assert not day[0].dst_adjusted


def test_scenario_12_sydney_weekly_sunday() -> None:
    occ = take("FREQ=WEEKLY;BYDAY=SU", "2027-03-28T02:30", "Australia/Sydney", 3)
    assert [o.occurrence_key for o in occ] == ["2027-03-28", "2027-04-04", "2027-04-11"]
    assert [o.utc for o in occ] == [Z("2027-03-27T15:30"), Z("2027-04-03T15:30"), Z("2027-04-10T16:30")]


def test_eu_spring_london_and_berlin() -> None:
    lon = take("FREQ=DAILY", "2027-03-27T01:30", "Europe/London", 3)
    assert [o.utc for o in lon] == [Z("2027-03-27T01:30"), Z("2027-03-28T01:30"), Z("2027-03-29T00:30")]
    assert [o.dst_adjusted for o in lon] == [False, True, False]
    ber = take("FREQ=DAILY", "2027-03-27T02:30", "Europe/Berlin", 3)
    assert [o.utc for o in ber] == [Z("2027-03-27T01:30"), Z("2027-03-28T01:30"), Z("2027-03-29T00:30")]
    assert [o.dst_adjusted for o in ber] == [False, True, False]


def test_us_fall_back_fires_once_and_kolkata_never_shifts() -> None:
    occ = take("FREQ=DAILY", "2027-11-06T01:30", "America/New_York", 3)
    assert [o.utc for o in occ] == [Z("2027-11-06T05:30"), Z("2027-11-07T05:30"), Z("2027-11-08T06:30")]
    kol = take("FREQ=DAILY", "2027-03-13T08:00", "Asia/Kolkata", 4)
    assert {o.utc.time().isoformat() for o in kol} == {"02:30:00"}
    assert not any(o.dst_adjusted for o in kol)


# ------------------------------------------------------------------ scenario 13 / 14
def test_scenario_13_floating_vs_fixed_across_zone_change() -> None:
    meds_rule, call_rule = "FREQ=DAILY", "FREQ=DAILY"
    day_after = Z("2027-01-14T23:00")
    # before the user confirms the switch everything still resolves in New York
    meds_ny = take(meds_rule, "2027-01-10T08:00", rec.effective_tz("floating", None, "America/New_York"), 1, day_after)[
        0
    ]
    call_ny = take(
        call_rule,
        "2027-01-10T10:00",
        rec.effective_tz("fixed_zone", "America/New_York", "America/New_York"),
        1,
        day_after,
    )[0]
    assert meds_ny.utc == Z("2027-01-15T13:00") and call_ny.utc == Z("2027-01-15T15:00")
    # after confirming the switch to Berlin
    meds_be = take(meds_rule, "2027-01-10T08:00", rec.effective_tz("floating", None, "Europe/Berlin"), 1, day_after)[0]
    call_be = take(
        call_rule, "2027-01-10T10:00", rec.effective_tz("fixed_zone", "America/New_York", "Europe/Berlin"), 1, day_after
    )[0]
    assert meds_be.local.strftime("%H:%M") == "08:00" and meds_be.tz == "Europe/Berlin"
    assert utc_to_local(call_be.utc, "Europe/Berlin").strftime("%H:%M") == "16:00"
    assert call_be.tz == "America/New_York"


def test_scenario_14_kolkata_user_los_angeles_call_across_us_dst() -> None:
    occ = take("FREQ=DAILY", "2027-03-12T10:00", "America/Los_Angeles", 4)
    kolkata = [utc_to_local(o.utc, "Asia/Kolkata").strftime("%Y-%m-%d %H:%M") for o in occ]
    assert kolkata == ["2027-03-12 23:30", "2027-03-13 23:30", "2027-03-14 22:30", "2027-03-15 22:30"]


# ------------------------------------------------------------------ next_occurrence / until / count
def test_next_occurrence_after_instant() -> None:
    nxt = rec.next_occurrence("FREQ=DAILY", "2027-03-12T09:00", "Europe/Berlin", Z("2027-03-14T07:00"))
    assert nxt is not None and nxt.occurrence_key == "2027-03-14"
    # exactly at an occurrence -> strictly after
    nxt = rec.next_occurrence("FREQ=DAILY", "2027-03-12T09:00", "Europe/Berlin", nxt.utc)
    assert nxt is not None and nxt.occurrence_key == "2027-03-15"
    # before dtstart
    first = rec.next_occurrence("FREQ=DAILY", "2027-03-12T09:00", "Europe/Berlin", Z("2020-01-01T00:00"))
    assert first is not None and first.occurrence_key == "2027-03-12"


def test_count_and_until_end_the_series() -> None:
    assert len(list(rec.occurrences("FREQ=DAILY;COUNT=3", "2027-01-01T09:00", "UTC"))) == 3
    rule = rec.spec_to_rrule(RecurSpec(freq="daily", until="2027-01-03"))
    keys = [o.occurrence_key for o in rec.occurrences(rule, "2027-01-01T09:00", "UTC")]
    assert keys == ["2027-01-01", "2027-01-02", "2027-01-03"]
    assert rec.next_occurrence("FREQ=DAILY;COUNT=3", "2027-01-01T09:00", "UTC", Z("2027-01-03T09:00")) is None


def test_bad_dtstart_rejected() -> None:
    with pytest.raises(RecurSpecError):
        list(rec.occurrences("FREQ=DAILY", "2027-01-01 09:00:00Z", "UTC"))
    with pytest.raises(RecurSpecError):
        list(rec.occurrences("FREQ=DAILY", "not a date", "UTC"))


def test_naive_after_rejected() -> None:
    with pytest.raises(RecurSpecError):
        rec.next_occurrence("FREQ=DAILY", "2027-01-01T09:00", "UTC", datetime(2027, 1, 1))


def test_effective_tz_requires_tz_for_fixed() -> None:
    with pytest.raises(ValueError, match="fixed_zone"):
        rec.effective_tz("fixed_zone", None, "UTC")


def test_bad_rrule_text_rejected_at_expansion() -> None:
    with pytest.raises(RecurSpecError):
        list(rec.occurrences("FREQ=NEVER", "2027-01-01T09:00", "UTC"))
