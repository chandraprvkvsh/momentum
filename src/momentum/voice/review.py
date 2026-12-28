"""Clarification chips for a transcript: hedges (the voice-notes skill table), numbers and times heard, and
low-confidence segments. Each chip is a question for the person. Nothing here guesses, schedules or edits text.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from momentum.voice.types import Segment

__all__ = ["LOW_LOGPROB", "build_chips"]

LOW_LOGPROB = -0.8
MAX_CHIPS = 24

_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
    "eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand"
)
_NUMBER_WORDS = rf"(?:{_WORDS})(?:[- ](?:{_WORDS}))?"
_HOURS = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\d{1,2}(?::\d{2})?)"

# (pattern, question). Matches are shown as written in the transcript.
_HEDGES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\baround " + _HOURS + r"\b", re.I), "Morning or afternoon?"),
    (re.compile(r"\bmaybe\b", re.I), "This will be proposed, not scheduled. Add a day if you want it planned."),
    (re.compile(r"\bsometime\b", re.I), "Which day?"),
    (re.compile(r"\bat some point\b", re.I), "This will be kept as a note. Add a day if it should be a task."),
    (re.compile(r"\bby the end of\b", re.I), "Which one: the last day, or the last working day?"),
)

_TIMES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:half|quarter) (?:past|to) (?:" + _NUMBER_WORDS + r"|\d{1,2})\b", re.I),
    re.compile(r"\b(?:\d{1,2}(?::\d{2})?|" + _NUMBER_WORDS + r") ?(?:[ap]\.?m\.?|o'?clock)(?=\W|$)", re.I),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(r"\b(?:noon|midnight)\b", re.I),
    # "fifteen thirty", "thirteen hundred": a spoken 24-hour time
    re.compile(
        r"\b(?:ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|twenty-one|"
        r"twenty-two|twenty-three) (?:hundred|fifteen|thirty|forty-five|forty five|oh [a-z]+)\b",
        re.I,
    ),
)
_NUMBERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d+(?:st|nd|rd|th)\b", re.I),
    re.compile(r"\b\d+(?:[.,]\d+)?\b"),
    re.compile(r"\b" + _NUMBER_WORDS + r"\b", re.I),
)


def _free(span: tuple[int, int], taken: Sequence[tuple[int, int]]) -> bool:
    return not any(span[0] < end and start < span[1] for start, end in taken)


def _chip(kind: str, text: str, question: str, *, confirm: bool) -> dict[str, Any]:
    return {"kind": kind, "text": text, "question": question, "needs_confirm": confirm}


def build_chips(segments: Sequence[Segment]) -> list[dict[str, Any]]:
    chips: list[dict[str, Any]] = []
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        taken: list[tuple[int, int]] = []
        for pattern, question in _HEDGES:
            for m in pattern.finditer(text):
                if _free(m.span(), taken):
                    taken.append(m.span())
                    chips.append(_chip("hedge", m.group(0), question, confirm=False))
        for kind, patterns in (("time", _TIMES), ("number", _NUMBERS)):
            for pattern in patterns:
                for m in pattern.finditer(text):
                    if _free(m.span(), taken):
                        taken.append(m.span())
                        chips.append(
                            _chip(kind, m.group(0), f'Heard the {kind} "{m.group(0)}". Is that right?', confirm=True)
                        )
        if seg.avg_logprob < LOW_LOGPROB:
            note = "The speech recogniser was not sure about these words. Check names and numbers."
            chips.append(_chip("unsure", text, note, confirm=True))
    return chips[:MAX_CHIPS]
