"""P13: stated preferences in the standing context become structured candidates (`planner/structure.py`).

A closed, small grammar; pure; no model. Every value in a candidate must trace to the quote it came from, and
anything ambiguous is left alone (it is never guessed).
"""

from __future__ import annotations

import copy
import time
from typing import Any

import pytest

from momentum.daemon import copy as daemon_copy
from momentum.planner import structure

S43 = "I never take calls before 10, gym Mon/Wed/Fri 7-8am"


def kinds(cands: list[structure.Candidate]) -> list[str]:
    return sorted(c.kind for c in cands)


def only(text: str) -> structure.Candidate:
    found = structure.extract(text)
    assert len(found) == 1, found
    return found[0]


def windows(text: str) -> list[tuple[Any, ...]]:
    return sorted(
        (tuple(c.payload["weekdays"]), c.payload["start"], c.payload["end"], c.payload["kind"], c.payload["role"])
        for c in structure.extract(text)
        if c.kind == "availability_change"
    )


def test_s43_one_preference_and_three_availability_candidates() -> None:
    found = structure.extract(S43)
    assert kinds(found) == ["availability_change"] * 3 + ["preference"]
    pref = next(c for c in found if c.kind == "preference")
    assert (pref.payload["key"], pref.payload["value"]) == ("no_tasks_before", "10:00")
    assert windows(S43) == [
        ((0,), "07:00", "08:00", "unavailable", "protected"),
        ((2,), "07:00", "08:00", "unavailable", "protected"),
        ((4,), "07:00", "08:00", "unavailable", "protected"),
    ]
    for c in found:
        assert S43[c.span[0] : c.span[1]] == c.quote
        assert structure.traces(c.payload, c.quote)
        assert c.payload["title"] and c.payload["why"]


@pytest.mark.parametrize(
    ("text", "key", "value"),
    [
        ("No meetings before 10am.", "no_tasks_before", "10:00"),
        ("I never schedule anything before 9:30", "no_tasks_before", "09:30"),
        ("nothing before 11", "no_tasks_before", "11:00"),
        ("I don't work after 6pm", "no_tasks_after", "18:00"),
        ("nothing after 18:30", "no_tasks_after", "18:30"),
        ("no work after 6", "no_tasks_after", "18:00"),
        ("No calls after 8 pm please", "no_tasks_after", "20:00"),
    ],
)
def test_time_limits(text: str, key: str, value: str) -> None:
    c = only(text)
    assert (c.kind, c.payload["key"], c.payload["value"]) == ("preference", key, value)
    assert structure.traces(c.payload, c.quote)


@pytest.mark.parametrize("text", ["never before 4", "no calls before 13pm", "nothing after 25:00", "before 10 is fine"])
def test_ambiguous_or_impossible_limits_are_left_alone(text: str) -> None:
    assert structure.extract(text) == []


def test_work_window_with_a_day_range() -> None:
    assert windows("I work 9-5 Mon-Fri") == [((d,), "09:00", "17:00", "work", "work_window") for d in range(5)]
    assert windows("Working hours are 8 to 4 Monday to Wednesday") == [
        ((d,), "08:00", "16:00", "work", "work_window") for d in range(3)
    ]


def test_a_time_range_with_no_days_is_not_guessed() -> None:
    assert structure.extract("I work 9-5") == []


def test_labelled_window_values() -> None:
    assert windows("Deep work Tue/Thu 9-12") == [
        ((1,), "09:00", "12:00", "focus_high", "energy_high"),
        ((3,), "09:00", "12:00", "focus_high", "energy_high"),
    ]
    assert windows("school run Mon-Fri 8-9am") == [
        ((d,), "08:00", "09:00", "unavailable", "protected") for d in range(5)
    ]
    assert windows("emails Mon 4-5pm") == [((0,), "16:00", "17:00", "focus_low", "energy_low")]
    assert windows("Mon 7-8am gym") == [((0,), "07:00", "08:00", "unavailable", "protected")]


@pytest.mark.parametrize("text", ["gym 1-2 Mon", "meet 3-4 Tue", "gym 7-8"])
def test_ambiguous_clock_ranges_are_left_alone(text: str) -> None:
    assert structure.extract(text) == []


def test_protected_days_and_parts_of_days() -> None:
    assert windows("keep Sunday free") == [((6,), "00:00", "00:00", "unavailable", "protected")]
    assert windows("Sundays are for family") == [((6,), "00:00", "00:00", "unavailable", "protected")]
    assert windows("protect Friday afternoons") == [((4,), "14:00", "19:00", "unavailable", "protected")]


def test_no_meeting_blocks() -> None:
    assert windows("no meetings on Tuesday mornings") == [((1,), "09:00", "14:00", "focus_high", "no_meeting")]


def test_energy_by_time_of_day_uses_the_owners_part_of_day_times() -> None:
    assert windows("I'm sharpest in the mornings") == [(tuple(range(7)), "09:00", "14:00", "focus_high", "energy_high")]
    assert windows("I get tired in the afternoon") == [(tuple(range(7)), "14:00", "19:00", "focus_low", "energy_low")]
    mine = {"morning": "07:00", "afternoon": "12:00", "evening": "18:00", "night": "22:00", "tonight": "20:00"}
    (c,) = structure.extract("my best focus is in the morning", part_of_day=mine)
    assert (c.payload["start"], c.payload["end"], c.payload["derived_from"]) == ("07:00", "12:00", "part_of_day")


@pytest.mark.parametrize(
    ("text", "value"),
    [("add a 50% buffer", 1.5), ("tasks take 1.5x as long as I think", 1.5), ("a buffer of 20%", 1.2)],
)
def test_buffer(text: str, value: float) -> None:
    c = only(text)
    assert (c.kind, c.payload["key"], c.payload["value"]) == ("preference", "buffer_default", value)
    assert structure.traces(c.payload, c.quote)


@pytest.mark.parametrize("text", ["a 300% buffer", "tasks take 5x as long", "I like mornings", "Mondays are fine"])
def test_out_of_range_or_unrelated_text_gives_nothing(text: str) -> None:
    assert structure.extract(text) == []


def test_duplicates_in_the_text_collapse() -> None:
    assert len(structure.extract("gym Mon 7-8am\n" * 30)) == 1


def test_the_number_of_candidates_is_capped() -> None:
    text = "\n".join(
        f"gym {d} {h}-{h + 1}am" for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun") for h in (6, 7, 8)
    )
    assert len(structure.extract(text)) == structure.MAX_CANDIDATES


def test_labels_are_clean_labels_and_titles_pass_the_strict_copy_lint() -> None:
    (c,) = structure.extract("<b>gym</b> <script>x</script> Mon 7-8am")
    assert "<" not in c.payload["title"] and "<" not in c.payload["label"]
    for text in (
        "no calls before 10",
        "gym Mon 7-8am",
        "I work 9-5 Mon-Fri",
        "sharpest in the mornings",
        "add a 50% buffer",
        "keep Sunday free",
    ):
        for cand in structure.extract(text):
            for field in ("title", "why"):
                assert daemon_copy.lint_strict(cand.payload[field]) == [], (text, cand.payload[field])


def test_pathological_text_cannot_stall_the_extractor() -> None:
    started = time.monotonic()
    for text in ("never " * 1500 + "before", "gym " + "Mon/" * 1500, "no " * 2500 + "after", "work " * 1500 + "9-"):
        structure.extract(text[:8000])
    assert time.monotonic() - started < 2


# ------------------------------------------------------------------ the trace guard


def good() -> tuple[dict[str, Any], str]:
    c = only("gym Mon 7-8am")
    return c.payload, c.quote


def test_traces_accepts_the_real_candidate() -> None:
    payload, quote = good()
    assert structure.traces(payload, quote)


@pytest.mark.parametrize(
    ("field", "value"),
    [("start", "09:00"), ("end", "17:00"), ("weekdays", [3]), ("weekdays", [0, 1]), ("start", "07:30")],
)
def test_a_value_the_quote_does_not_state_does_not_trace(field: str, value: Any) -> None:
    payload, quote = good()
    bad = copy.deepcopy(payload)
    bad[field] = value
    assert not structure.traces(bad, quote)


def test_a_stated_token_must_be_in_the_quote() -> None:
    payload, quote = good()
    bad = {**payload, "stated": ["Tue"]}
    assert not structure.traces(bad, quote)
    assert not structure.traces({**payload, "stated": []}, quote)
    assert not structure.traces({k: v for k, v in payload.items() if k != "stated"}, quote)


def test_a_preference_value_must_follow_from_what_was_stated() -> None:
    c = only("no calls before 10")
    assert structure.traces(c.payload, c.quote)
    assert not structure.traces({**c.payload, "value": "09:00"}, c.quote)
    b = only("add a 50% buffer")
    assert not structure.traces({**b.payload, "value": 1.9}, b.quote)
    assert not structure.traces({**b.payload, "key": "load_cap_min"}, b.quote)


def test_a_derived_window_must_come_from_a_known_source() -> None:
    (c,) = structure.extract("sharpest in the mornings")
    assert structure.traces(c.payload, c.quote)
    assert not structure.traces({**c.payload, "derived_from": "somewhere"}, c.quote)
    assert not structure.traces({**c.payload, "weekdays": [0, 1]}, c.quote)  # 'mornings' does not name Mon and Tue


def test_a_comma_before_and_in_a_day_list_keeps_every_day() -> None:
    """Live S43: the model wrote "Mondays, Wednesdays, and Fridays"; only "Fridays" (label "and") was found."""
    for text in (
        "Gym on Mondays, Wednesdays, and Fridays from 7 to 8am.",
        "Gym on Mondays, Wednesdays and Fridays from 7 to 8am.",
        "Gym Mon, Wed, & Fri 7-8am",
    ):
        found = windows(text)
        assert sorted(w[0] for w in found) == [(0,), (2,), (4,)], text
        assert {w[1:3] for w in found} == {("07:00", "08:00")}, text
    titles = {c.payload["title"] for c in structure.extract("Gym on Mondays, Wednesdays, and Fridays from 7 to 8am.")}
    assert all(t.lower().startswith("gym") for t in titles), titles
