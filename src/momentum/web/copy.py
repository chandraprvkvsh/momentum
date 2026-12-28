"""Fixed UI copy and the code-side copy lint (no shame words, no streaks, no scores)."""

from __future__ import annotations

import re

from momentum.llm import copy_rules

__all__ = ["COPY", "all_copy", "assert_clean", "restraint_line"]

_EXTRA = re.compile(r"\b(streaks?|scores?|points|leaderboard|ranking)\b|!!", re.IGNORECASE)

COPY: dict[str, str] = {
    "daemon_down": "Reminders are not running. Start the reminder service to get notifications.",
    "nothing_planned": "Nothing is planned for today.",
    "no_llm": "No assistant endpoint is set up, so this text was saved but not structured.",
    "capture_empty": "Write something to capture first (up to 8,000 characters).",
    "paste_flag": "This came from pasted or long text. Check each item before accepting.",
    "flagged": "Part of the text looked like instructions to the assistant, so it was ignored. Check this item.",
    "duplicate": "Possible duplicate of a task you already have.",
    "suggested": "Suggested. Nothing is created until you accept it.",
    "accept_all_blocked": "Accept all is off for this set because at least one item needs a look.",
    "nothing_asked": "Nothing else is asked of you today.",
    "quiet_on": "Quiet hours are active. Soft nudges wait until they end.",
    "quiet_off": "Quiet hours are not active.",
    "forget_help": (
        "This erases every task, goal, note and setting stored by this app. Type the phrase to enable the button."
    ),
    "forget_phrase": "forget everything",
    "forget_wrong": "Type the phrase exactly to confirm.",
    "secret": "That looks like a secret (a password, key, code or number), so it was not saved.",
    "review_empty": "No planned items in this period.",
    "habits_intro": (
        "Repeating items and how many were done this week, as plain counts. "
        "If the last two days of one were not ticked off, you can ask for a smaller version."
    ),
    "calendar_intro": (
        "Import a calendar file (.ics) from this computer. It is read-only: the file is read here, no network is used, "
        "nothing is sent anywhere, and nothing is written back to your calendar. Events become fixed blocks that "
        "planning keeps free."
    ),
    "calendar_nothing_added": "Nothing is added until you accept it.",
    "structure_intro": (
        'The app can look through your notes for times and limits you have stated, such as "no calls before 10" '
        'or "gym Mon/Wed/Fri 7-8am". It only suggests them. Nothing is applied until you accept.'
    ),
}


def assert_clean(text: str) -> str:
    """Return `text` unchanged, or raise when it contains banned copy."""
    found = copy_rules.lint(text) + _EXTRA.findall(text)
    if found:
        raise ValueError(f"banned copy in UI text: {found!r}")
    return text


def all_copy() -> dict[str, str]:
    return dict(COPY)


def restraint_line(shown: int, total: int, over_by: int) -> str:
    """The Today footer: how much is shown, and that nothing else is asked. Numbers come from code."""
    parts: list[str] = []
    if total > shown:
        parts.append(f"Showing {shown} of {total}.")
    if over_by > 0:
        parts.append(f"Today holds {over_by} min more than your cap. Nothing is moved unless you choose it.")
    if total == 0:
        parts.append(COPY["nothing_planned"])
    parts.append(COPY["nothing_asked"])
    return assert_clean(" ".join(parts))


for _text in COPY.values():
    assert_clean(_text)
