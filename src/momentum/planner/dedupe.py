"""Duplicate detection for new task titles (PLAN section 4.2, deterministic list).

Rule: normalised token Jaccard >= 0.6 against any active task title, OR the same due date and
Jaccard >= 0.4. A hit flags `dedupe_of_task_id`; the default action is 'skip' (create nothing).
Normalisation folds case and punctuation, drops a small stopword list and applies simple stemming.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

__all__ = [
    "DEFAULT_ACTION",
    "JACCARD_SAME_DUE",
    "JACCARD_TITLE",
    "ActiveReminder",
    "ActiveTitle",
    "DedupeMatch",
    "ReminderMatch",
    "find_duplicate",
    "find_duplicate_reminder",
    "jaccard",
    "normalise",
    "stem",
]

JACCARD_TITLE = 0.6
JACCARD_SAME_DUE = 0.4
DEFAULT_ACTION = "skip"

STOPWORDS = frozenset(
    {"a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "at", "by", "with", "my", "me", "i"}
    | {"up", "out", "it", "is", "be", "this", "that", "some"}
)
_NON_WORD = re.compile(r"[^a-z0-9]+")


def stem(word: str) -> str:
    """Very small suffix stripper: calls/called/calling -> call, invoices -> invoic, running -> run."""
    if len(word) > 4 and word.endswith("ies"):
        word = word[:-3] + "y"
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            word = word[: -len(suffix)]
            if len(word) > 2 and word[-1] == word[-2] and word[-1] not in "aeiouls":
                word = word[:-1]
            break
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    return word


def normalise(title: str) -> frozenset[str]:
    """Set of stemmed content tokens of a title."""
    text = title.lower().replace("'", "").replace("\u2019", "")
    tokens = (t for t in _NON_WORD.split(text) if t)
    return frozenset(stem(t) for t in tokens if t not in STOPWORDS)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


@dataclass(frozen=True, slots=True)
class ActiveTitle:
    task_id: int
    title: str
    due_date: date | None = None


@dataclass(frozen=True, slots=True)
class DedupeMatch:
    dedupe_of_task_id: int
    score: float
    rule: str
    """'title' (Jaccard >= 0.6) or 'same_due_date' (same due date and Jaccard >= 0.4)."""
    default_action: str = DEFAULT_ACTION


def find_duplicate(title: str, due_date: date | None, active: Iterable[ActiveTitle]) -> DedupeMatch | None:
    """Best matching active task, or None. Ties go to the lowest task id."""
    tokens = normalise(title)
    best: DedupeMatch | None = None
    for other in active:
        score = jaccard(tokens, normalise(other.title))
        if score >= JACCARD_TITLE:
            rule = "title"
        elif due_date is not None and other.due_date == due_date and score >= JACCARD_SAME_DUE:
            rule = "same_due_date"
        else:
            continue
        candidate = DedupeMatch(other.task_id, round(score, 4), rule)
        if best is None or (candidate.score, -candidate.dedupe_of_task_id) > (best.score, -best.dedupe_of_task_id):
            best = candidate
    return best


@dataclass(frozen=True, slots=True)
class ActiveReminder:
    reminder_id: int | None
    """None for a reminder earlier in the same capture batch (not stored yet)."""
    title: str
    when: str | None
    """'YYYY-MM-DDTHH:MM', 'YYYY-MM-DD' (time not chosen yet) or 'rec:<rrule>|<HH:MM>' for a recurring one."""


@dataclass(frozen=True, slots=True)
class ReminderMatch:
    reminder_id: int | None
    score: float
    default_action: str = DEFAULT_ACTION


def _same_moment(a: str, b: str) -> bool:
    if a.startswith("rec:") or b.startswith("rec:"):
        return a == b
    if a[:10] != b[:10]:
        return False
    return len(a) < 16 or len(b) < 16 or a[:16] == b[:16]


def find_duplicate_reminder(title: str, when: str | None, existing: Iterable[ActiveReminder]) -> ReminderMatch | None:
    """First reminder with the same wording (Jaccard >= 0.6) at the same moment. A reminder whose day or time is not
    known yet is never matched. Ties go to the earliest in `existing`."""
    if when is None:
        return None
    tokens = normalise(title)
    for other in existing:
        score = jaccard(tokens, normalise(other.title))
        if other.when is not None and score >= JACCARD_TITLE and _same_moment(when, other.when):
            return ReminderMatch(other.reminder_id, round(score, 4))
    return None
