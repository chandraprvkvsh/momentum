"""Deterministic notification copy and the copy-lint.

Every title and body is built from the fixed templates below plus the reminder's own title
(the user's words). No model text is ever shown in a notification. The templates are linted at
import time: a banned word in a template stops the daemon from starting, so shame language cannot
ship by accident. User-supplied words are not linted (they are the user's own text).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = [
    "BANNED",
    "EXTRA_BANNED",
    "MAX_PLAN_TITLES",
    "MAX_PLAN_TITLE_CHARS",
    "PROACTIVE_TEMPLATES",
    "TEMPLATES",
    "CopyLintError",
    "assert_clean",
    "assert_clean_strict",
    "balance_notice",
    "bundle_notice",
    "daily_plan_notice",
    "digest",
    "escalation_body",
    "late_label",
    "lint",
    "lint_strict",
    "missed",
    "past_date_notice",
    "reminder",
    "weekly_review_notice",
    "zone_prompt",
]

BANNED = (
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
MAX_DIGEST_LINES = 10
EXTRA_BANNED = ("streak", "streaks", "score", "scores", "points", "leaderboard", "ranking")
"""Added for the proactive notices (P12): no streaks, no scores, no rankings. The shame words in BANNED apply too."""
_EXTRA_PATTERNS = {word: re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE) for word in EXTRA_BANNED}
MAX_PLAN_TITLES = 3
MAX_PLAN_TITLE_CHARS = 60


class CopyLintError(ValueError):
    """A banned word was found in notification text."""


def lint(text: str) -> list[str]:
    """Banned words found in `text` (empty list means clean)."""
    return [word for word, pattern in _PATTERNS.items() if pattern.search(text)]


def assert_clean(text: str) -> str:
    found = lint(text)
    if found:
        raise CopyLintError(f"banned word(s) in notification copy: {found}")
    return text


def lint_strict(text: str) -> list[str]:
    """The shame words of `lint` plus streaks, scores and rankings. Used for the proactive notices."""
    return [*lint(text), *(word for word, pattern in _EXTRA_PATTERNS.items() if pattern.search(text))]


def assert_clean_strict(text: str) -> str:
    found = lint_strict(text)
    if found:
        raise CopyLintError(f"banned word(s) in notification copy: {found}")
    return text


TEMPLATES: dict[str, str] = {
    "reminder_body": "Due at {time}",
    "reminder_body_dst": "Due at {time} (moved for DST)",
    "digest_title_catch_up": "While you were away: {count}",
    "digest_title_together": "{count} due",
    "digest_line": "- {title}",
    "digest_line_late": "- {title} ({late})",
    "digest_more": "...and {n} more",
    "late_by_hours": "late by {h}h {m}m",
    "late_by_minutes": "late by {m}m",
    "on_time": "on time",
    "escalation": "Reschedule, make it smaller, or let it go?",
    "missed_body": "Not shown at the time ({late})",
    "missed_body_many": "Not shown {n} times (latest {late})",
    "zone_title": "Time zone",
    "zone_body": "You seem to be in {zone} now. Switch?",
    "unit_reminder_one": "1 reminder",
    "unit_reminder_many": "{count} reminders",
}
for _name, _skeleton in TEMPLATES.items():
    assert_clean(_skeleton)


def late_label(late_s: int) -> str:
    """'late by 2h 5m', 'late by 12m', or 'on time' (under a minute)."""
    minutes_total = max(late_s, 0) // 60
    if minutes_total == 0:
        return TEMPLATES["on_time"]
    hours, minutes = divmod(minutes_total, 60)
    if hours:
        return TEMPLATES["late_by_hours"].format(h=hours, m=minutes)
    return TEMPLATES["late_by_minutes"].format(m=minutes)


def reminder(title: str, due_local: str, dst_adjusted: bool) -> tuple[str, str]:
    """Title and body for one reminder. `due_local` is YYYY-MM-DDTHH:MM."""
    clock = due_local.split("T", 1)[1][:5] if "T" in due_local else due_local
    key = "reminder_body_dst" if dst_adjusted else "reminder_body"
    return title, TEMPLATES[key].format(time=clock)


def _count(n: int) -> str:
    return TEMPLATES["unit_reminder_one"] if n == 1 else TEMPLATES["unit_reminder_many"].format(count=n)


def digest(items: Sequence[tuple[str, int]], *, catch_up: bool) -> tuple[str, str]:
    """One digest for several reminders: (title, body). `items` are (title, late_by_seconds)."""
    if catch_up:
        title = TEMPLATES["digest_title_catch_up"].format(count=_count(len(items)))
    else:
        title = TEMPLATES["digest_title_together"].format(count=_count(len(items)))
    lines: list[str] = []
    for text, late_s in items[:MAX_DIGEST_LINES]:
        if catch_up:
            lines.append(TEMPLATES["digest_line_late"].format(title=text, late=late_label(late_s)))
        else:
            lines.append(TEMPLATES["digest_line"].format(title=text))
    if len(items) > MAX_DIGEST_LINES:
        lines.append(TEMPLATES["digest_more"].format(n=len(items) - MAX_DIGEST_LINES))
    return title, "\n".join(lines)


def escalation_body() -> str:
    return TEMPLATES["escalation"]


def missed(title: str, late_s: int, count: int = 1) -> tuple[str, str]:
    """`count` occurrences of the same reminder were not shown; `late_s` belongs to the latest one."""
    if count > 1:
        return title, TEMPLATES["missed_body_many"].format(n=count, late=late_label(late_s))
    return title, TEMPLATES["missed_body"].format(late=late_label(late_s))


def zone_prompt(zone: str) -> tuple[str, str]:
    return TEMPLATES["zone_title"], TEMPLATES["zone_body"].format(zone=zone)


# --------------------------------------------------------------------------- proactive notices (P12)

PROACTIVE_TEMPLATES: dict[str, str] = {
    "bundle_title": "Suggested adjustments",
    "bundle_body_one": "1 change is ready to look at. Nothing changes unless you accept it.",
    "bundle_body_many": "{count} changes are ready to look at. Nothing changes unless you accept them.",
    "plan_title": "Today",
    "plan_body": "{count} planned, {minutes} min of {cap} min",
    "plan_line": "- {title}",
    "weekly_title": "Weekly review",
    "weekly_body": "Your week is ready to look back on, when you want to. Nothing changes unless you say so.",
    "balance_title": "Balance",
    "balance_body": (
        "Several things are stacking up this week. A short look, with one small option, is on the Balance page. "
        "Nothing changes unless you say so."
    ),
    "past_title": "Past their date",
    "past_body_one": "1 open item has a date that has passed. Move it, shrink it or let it go when you are ready.",
    "past_body_many": "{count} open items have a date that has passed. Move, shrink or let go when you are ready.",
}
for _name, _skeleton in PROACTIVE_TEMPLATES.items():
    assert_clean_strict(_skeleton)


def bundle_notice(count: int) -> tuple[str, str]:
    """Title and body for the one notice about the day's bundle (1 to 3 proposals)."""
    if not 1 <= count <= 3:
        raise ValueError("a bundle holds one to three proposals")
    key = "bundle_body_one" if count == 1 else "bundle_body_many"
    return PROACTIVE_TEMPLATES["bundle_title"], PROACTIVE_TEMPLATES[key].format(count=count)


def _shorten(text: str) -> str:
    one_line = " ".join(text.split())
    if len(one_line) <= MAX_PLAN_TITLE_CHARS:
        return one_line
    return one_line[: MAX_PLAN_TITLE_CHARS - 1].rstrip() + "\u2026"


def daily_plan_notice(count: int, load_min: int, cap_min: int, titles: Sequence[str]) -> tuple[str, str]:
    """The optional morning plan: how many items, how many minutes, and up to three of the person's own titles.

    The numbers are counts and minutes, never a rating of the person. The titles are the person's own words.
    """
    lines = [PROACTIVE_TEMPLATES["plan_body"].format(count=count, minutes=load_min, cap=cap_min)]
    lines.extend(PROACTIVE_TEMPLATES["plan_line"].format(title=_shorten(t)) for t in titles[:MAX_PLAN_TITLES] if t)
    return PROACTIVE_TEMPLATES["plan_title"], "\n".join(lines)


def weekly_review_notice() -> tuple[str, str]:
    """The Sunday notice that the weekly review is ready. Fixed words, no numbers, no rating."""
    return PROACTIVE_TEMPLATES["weekly_title"], PROACTIVE_TEMPLATES["weekly_body"]


def balance_notice() -> tuple[str, str]:
    """The weekly Balance notice: fixed words, no numbers, no rating, no detail about the person's life."""
    return PROACTIVE_TEMPLATES["balance_title"], PROACTIVE_TEMPLATES["balance_body"]


def past_date_notice(count: int, titles: Sequence[str]) -> tuple[str, str]:
    """Items whose date has passed: a count in calm words and up to three of the person's own titles."""
    if count < 1:
        raise ValueError("there is nothing past its date")
    key = "past_body_one" if count == 1 else "past_body_many"
    lines = [PROACTIVE_TEMPLATES[key].format(count=count)]
    lines.extend(PROACTIVE_TEMPLATES["plan_line"].format(title=_shorten(t)) for t in titles[:MAX_PLAN_TITLES] if t)
    return PROACTIVE_TEMPLATES["past_title"], "\n".join(lines)
