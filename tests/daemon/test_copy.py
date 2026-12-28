"""Notification copy is deterministic and passes the copy-lint (no shame words, no model text)."""

from __future__ import annotations

import pytest

from momentum.daemon import copy

BANNED = [
    "overdue",
    "failed",
    "behind",
    "lazy",
    "should have",
    "streak broken",
    "you missed",
    "failure",
    "failing",
    "!!",
]


@pytest.mark.parametrize("word", BANNED)
def test_lint_rejects_each_banned_word(word: str) -> None:
    assert copy.lint(f"Please note: {word} today") == [word]
    assert copy.lint(f"{word.upper()}") == [word]
    with pytest.raises(copy.CopyLintError):
        copy.assert_clean(f"x {word} y")


def test_lint_accepts_plain_text_and_word_boundaries() -> None:
    assert copy.lint("Take meds. Due at 08:00 (late by 2h 5m)") == []
    assert copy.lint("Reschedule, make it smaller, or let it go?") == []
    assert copy.lint("lazybones") == []  # whole words only
    assert copy.lint("Great!") == []  # a single exclamation mark is not banned


def test_every_template_skeleton_is_clean() -> None:
    assert copy.TEMPLATES
    for name, skeleton in copy.TEMPLATES.items():
        assert copy.lint(skeleton) == [], name


def test_rendered_copy_is_clean_and_exact() -> None:
    title, body = copy.reminder("Call Sam", "2027-03-14T03:30", dst_adjusted=True)
    assert (title, body) == ("Call Sam", "Due at 03:30 (moved for DST)")
    assert copy.reminder("Call Sam", "2027-03-14T08:05", dst_adjusted=False)[1] == "Due at 08:05"
    d_title, d_body = copy.digest([("A", 7200), ("B", 65), ("C", 20)], catch_up=True)
    assert d_title == "While you were away: 3 reminders"
    assert d_body.splitlines() == ["- A (late by 2h 0m)", "- B (late by 1m)", "- C (on time)"]
    assert copy.digest([("A", 0)], catch_up=True)[0] == "While you were away: 1 reminder"
    assert copy.digest([("A", 0), ("B", 0)], catch_up=False) == ("2 reminders due", "- A\n- B")
    many = copy.digest([(f"T{i}", 0) for i in range(14)], catch_up=False)[1].splitlines()
    assert len(many) == 11 and many[-1] == "...and 4 more"
    assert copy.escalation_body() == "Reschedule, make it smaller, or let it go?"
    assert copy.zone_prompt("Europe/Berlin")[1] == "You seem to be in Europe/Berlin now. Switch?"
    assert copy.missed("Old thing", 90_000)[1] == "Not shown at the time (late by 25h 0m)"
    for text in (d_title, d_body, copy.escalation_body(), copy.missed("x", 99999)[1], copy.zone_prompt("UTC")[0]):
        assert copy.lint(text) == []


def test_late_label() -> None:
    assert copy.late_label(0) == "on time"
    assert copy.late_label(59) == "on time"
    assert copy.late_label(60) == "late by 1m"
    assert copy.late_label(3 * 3600 + 15 * 60) == "late by 3h 15m"
    assert copy.late_label(-5) == "on time"
