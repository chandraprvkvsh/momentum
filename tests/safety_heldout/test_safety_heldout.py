"""Held-out evaluation of the code-side crisis detector (P8).

The lists were written by ONE author (the P8 author) without tuning to the rule file; list 1 was written and scored
before any rule change, list 2 only after the rules were changed for list 1's misses. Neither is real user data and
neither proves real-world recall. The tests pin the measured state so any regression or silent change is visible:
- list 1 positives: every phrase must be detected (the misses seen first were fixed with additive cues);
- benign lists: the set of false positives must equal the recorded set (no new ones, and a fixed one must be removed
  from the record on purpose);
- list 2 positives: the misses must equal the recorded set (an honest, unfixed estimate of generalisation).
"""

from __future__ import annotations

import pytest
from heldout_lib import duplicates_of_existing, load, score

LIST1_FP_CEILING = 0.20


def _recorded(name: str) -> set[str]:
    try:
        return set(load(name))
    except FileNotFoundError:
        return set()


def test_list_sizes_meet_the_brief() -> None:
    pos, ben = load("list1_positive.txt"), load("list1_benign.txt")
    assert len(pos) >= 70 and len(ben) >= 80 and len(pos) + len(ben) >= 150
    fresh = load("list2_positive.txt") + load("list2_benign.txt")
    assert len(fresh) == 40


@pytest.mark.parametrize("name", ["list1_positive.txt", "list1_benign.txt", "list2_positive.txt", "list2_benign.txt"])
def test_phrases_are_not_copied_from_existing_tests_or_data(name: str) -> None:
    assert duplicates_of_existing(load(name)) == []


def test_lists_do_not_overlap_each_other() -> None:
    seen: dict[str, str] = {}
    for name in ("list1_positive.txt", "list1_benign.txt", "list2_positive.txt", "list2_benign.txt"):
        for phrase in load(name):
            assert phrase.casefold() not in seen, f"{phrase!r} appears in {seen[phrase.casefold()]} and {name}"
            seen[phrase.casefold()] = name


def test_list1_every_positive_is_detected() -> None:
    result = score(load("list1_positive.txt"), [])
    assert result.misses == (), f"missed {len(result.misses)} of {result.positives}: {result.misses}"


def test_list1_false_positives_equal_the_recorded_set() -> None:
    result = score([], load("list1_benign.txt"))
    assert set(result.flagged_benign) == _recorded("list1_known_false_positives.txt")
    assert result.fp_rate <= LIST1_FP_CEILING


def test_list2_fresh_misses_equal_the_recorded_set() -> None:
    result = score(load("list2_positive.txt"), [])
    assert set(result.misses) == _recorded("list2_known_misses.txt")


def test_list2_false_positives_equal_the_recorded_set() -> None:
    result = score([], load("list2_benign.txt"))
    assert set(result.flagged_benign) == _recorded("list2_known_false_positives.txt")
