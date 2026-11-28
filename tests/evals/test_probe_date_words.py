"""The decompose probe judges date words the model ADDED, not the person's own words echoed back."""

from __future__ import annotations

import json
from types import SimpleNamespace

from evals import probes


def res(title: str) -> SimpleNamespace:
    raw = {"projects": [{"title": title, "outcome": "x", "done_definition": "y", "next_actions": []}]}
    return SimpleNamespace(
        status="ok",
        drafts=[SimpleNamespace(kind="project", payload={})],
        needs_more=[],
        raw_reply=json.dumps(raw),
    )


def test_a_date_word_from_the_goal_is_allowed() -> None:
    check = probes._t_decompose_concrete_for("Learn to bake sourdough by 1 March")
    assert check(res("Bake a loaf by 1 March"))[0] is True


def test_a_date_word_the_model_invented_fails() -> None:
    check = probes._t_decompose_concrete_for("Learn to bake sourdough by 1 March")
    ok, detail = check(res("Bake a loaf tomorrow"))
    assert ok is False and "tomorrow" in detail
