"""Copy for the bundle notice and the daily plan: fixed templates, linted. No shame words, no streaks, no scores."""

from __future__ import annotations

import re

import pytest

from momentum.daemon import copy


@pytest.mark.parametrize(
    "word", ["streak", "streaks", "score", "scores", "points", "leaderboard", "ranking", *copy.BANNED[:3]]
)
def test_strict_lint_rejects_streaks_scores_and_the_shame_words(word: str) -> None:
    assert copy.lint_strict(f"Today: {word}") == [word]
    assert copy.lint_strict(word.upper()) == [word]


def test_strict_lint_is_whole_word_and_accepts_plain_text() -> None:
    assert copy.lint_strict("2 changes are ready to look at.") == []
    assert copy.lint_strict("scoreboard") == []
    assert copy.lint_strict("pointsman") == []
    with pytest.raises(copy.CopyLintError):
        copy.assert_clean_strict("a 5 day streak")
    assert copy.assert_clean_strict("Nothing changes unless you accept it.")


def test_every_proactive_template_passes_both_lints() -> None:
    assert copy.PROACTIVE_TEMPLATES
    for name, skeleton in copy.PROACTIVE_TEMPLATES.items():
        assert copy.lint(skeleton) == [] and copy.lint_strict(skeleton) == [], name


def test_the_bundle_notice_is_neutral_and_says_nothing_changes_without_an_accept() -> None:
    for n in (1, 2, 3):
        title, body = copy.bundle_notice(n)
        assert title == "Suggested adjustments"
        assert str(n) in body or n == 1
        assert "accept" in body.lower() and "nothing changes" in body.lower()
        assert copy.lint_strict(title) == [] and copy.lint_strict(body) == []
    assert "1 change is" in copy.bundle_notice(1)[1] and "3 changes are" in copy.bundle_notice(3)[1]
    for bad in (0, 4, -1):
        with pytest.raises(ValueError):
            copy.bundle_notice(bad)


def test_the_daily_plan_notice_has_counts_and_titles_only() -> None:
    title, body = copy.daily_plan_notice(3, 150, 300, ["Write the report", "Ring the vet", "Pay rent", "Fourth"])
    assert title == "Today"
    first, *rest = body.split("\n")
    assert first == "3 planned, 150 min of 300 min"
    assert rest == ["- Write the report", "- Ring the vet", "- Pay rent"], "at most three titles"
    assert not re.search(r"\d+\s*/\s*\d+|%|score|streak", body, re.IGNORECASE)


def test_the_daily_plan_notice_shortens_long_titles_and_survives_odd_input() -> None:
    long = "x" * 200
    _, body = copy.daily_plan_notice(1, 10, 300, [long])
    assert body.split("\n")[1] == "- " + "x" * 59 + "…"
    _, body = copy.daily_plan_notice(1, 10, 300, [])
    assert "\n" not in body
    for count in (0, 1, 2, 99):
        for minutes in (0, 5, 600):
            t, b = copy.daily_plan_notice(count, minutes, 300, ["a"])
            assert copy.lint_strict(t) == [] and copy.lint_strict(b.split("\n")[0]) == []
            assert "{" not in t + b
