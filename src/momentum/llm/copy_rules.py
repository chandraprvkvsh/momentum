"""Banned-copy lint for model free text (PLAN section 4.1, ADDENDUM-1 C6).

A hit replaces the text with a fixed template. `source_quote` is the user's own text and is never linted.
"""

from __future__ import annotations

import re

__all__ = ["BANNED", "TEMPLATES", "WHY_BY_KIND", "CopyLintError", "apply_lint", "lint", "lint_templates"]

BANNED: tuple[str, ...] = (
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
)
_PATTERNS = {
    word: re.compile(re.escape(word) if word == "!!" else rf"\b{re.escape(word)}\b", re.IGNORECASE) for word in BANNED
}


class CopyLintError(ValueError):
    """A banned word was found in a fixed template."""


TEMPLATES: dict[str, str] = {
    "title": "Item from your note",
    "why": "A smaller step may fit better.",
    "reason": "Chosen from the list you gave.",
    "summary": "Here is the week in review.",
    "mvv": "Take the smallest first step.",
    "next_action": "Take the next small step.",
    "goal_hint": "Goal from your note.",
    "question": "Could you add a little more detail?",
    "text": "Note from your text.",
    "outcome": "A clear outcome to be confirmed.",
    "done_definition": "A done definition to be confirmed.",
    "if_then": "If it is 09:00 on a work day, then I will start.",
    "default": "Text replaced by a fixed template.",
}
WHY_BY_KIND: dict[str, str] = {
    "shrink": "A smaller first step may fit better.",
    "defer": "A fixed new slot may help.",
    "drop": "Marked as no longer wanted.",
    "carry": "Carried to the next day.",
    "split": "Smaller steps may be easier to start.",
    "capacity_change": "A lower load may fit better.",
}


def lint(text: str) -> list[str]:
    """Banned words found in `text`, in list order (empty list means clean)."""
    return [word for word, pattern in _PATTERNS.items() if pattern.search(text)]


def apply_lint(field: str, text: str) -> tuple[str, list[str]]:
    """Return (text or its template, hits). Unknown fields use the generic template."""
    hits = lint(text)
    if not hits:
        return text, []
    return TEMPLATES.get(field, TEMPLATES["default"]), hits


def lint_templates() -> None:
    """Raise if any fixed template carries banned copy (the same check runs in tests)."""
    for name, template in list(TEMPLATES.items()) + list(WHY_BY_KIND.items()):
        hits = lint(template)
        if hits:
            raise CopyLintError(f"template {name!r} contains banned copy: {hits}")


lint_templates()
