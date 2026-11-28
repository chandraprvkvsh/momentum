"""Banned-copy lint (changelog item 31): model free text is linted, source_quote never is."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from momentum.daemon import copy as daemon_copy
from momentum.llm import copy_rules
from momentum.llm.copy_rules import BANNED, TEMPLATES, apply_lint, lint, lint_templates

ROOT = Path(__file__).resolve().parents[3]


def test_banned_list_matches_the_spec_and_the_daemon_copy() -> None:
    assert set(BANNED) == {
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
    }
    assert tuple(BANNED) == tuple(daemon_copy.BANNED)


@pytest.mark.parametrize("word", [w for w in BANNED if w != "!!"])
def test_each_banned_word_is_caught_case_insensitively(word: str) -> None:
    assert lint(f"This is {word.upper()} now") == [word]
    assert lint(f"x {word} y") == [word]


def test_bang_bang() -> None:
    assert lint("Do it now!!") == ["!!"]
    assert lint("Do it now!") == []


def test_word_boundaries() -> None:
    assert lint("The feedback was fine and the sofa is behindhand-free") == []
    assert lint("hid behind the sofa") == ["behind"]
    assert lint("the failing grade") == ["failing"]


def test_clean_text() -> None:
    assert lint("Ring the vet at 4pm.") == []


def test_apply_lint_replaces_hits_with_a_deterministic_template() -> None:
    text, hits = apply_lint("why", "You are behind on this")
    assert hits == ["behind"] and text == TEMPLATES["why"]
    again, _ = apply_lint("why", "You are behind on this")
    assert again == text
    clean, none = apply_lint("why", "Slipped 2 times.")
    assert clean == "Slipped 2 times." and none == []


def test_unknown_field_uses_the_generic_template() -> None:
    text, hits = apply_lint("whatever_field", "This failed")
    assert hits == ["failed"] and text == TEMPLATES["default"]


def test_every_template_is_lint_clean() -> None:
    lint_templates()  # raises if any template has a hit
    for name, template in TEMPLATES.items():
        assert lint(template) == [], name


def test_lint_templates_raises_on_a_dirty_template(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TEMPLATES, "why", "You failed")
    with pytest.raises(copy_rules.CopyLintError):
        lint_templates()


def test_templates_cover_the_free_text_fields_the_validators_use() -> None:
    for field in (
        "title",
        "why",
        "reason",
        "summary",
        "mvv",
        "next_action",
        "goal_hint",
        "question",
        "text",
        "outcome",
        "done_definition",
        "if_then",
        "default",
    ):
        assert field in TEMPLATES, field


def test_daemon_templates_and_safety_copy_are_clean_too() -> None:
    from momentum import safety

    for name, template in daemon_copy.TEMPLATES.items():
        assert lint(template) == [], name
    assert lint(safety.crisis_copy("US").text) == []
    assert lint(safety.crisis_copy(None).text) == []
    from momentum.llm import chunking, tasks

    assert lint(chunking.NON_ENGLISH_MESSAGE) == []
    assert lint(tasks.FLAG_NOTICE) == []


OUTPUT_LINE = re.compile(r"^Output: (\{.*\})$", re.M)
FREE_TEXT_KEYS = {
    "why",
    "reason",
    "summary",
    "mvv",
    "next_action",
    "text",
    "question",
    "outcome",
    "done_definition",
    "if_then",
}


def free_text(obj: object) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in FREE_TEXT_KEYS and isinstance(value, str):
                found.append(value)
            else:
                found.extend(free_text(value))
    elif isinstance(obj, list):
        for entry in obj:
            if isinstance(entry, str):
                found.append(entry)
            else:
                found.extend(free_text(entry))
    return found


@pytest.mark.parametrize(
    "task",
    [
        "parse_capture",
        "context_intake",
        "decompose_goal",
        "rank_today",
        "weekly_review",
        "replan_options",
        "voice_cleanup",
    ],
)
def test_prompt_example_outputs_pass_the_lint_except_source_quote(task: str) -> None:
    for raw in OUTPUT_LINE.findall((ROOT / "prompts" / f"{task}.md").read_text(encoding="utf-8")):
        for text in free_text(json.loads(raw)):
            assert lint(text) == [], (task, text)
