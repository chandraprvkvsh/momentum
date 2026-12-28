"""Drop text that Whisper invents over silence or noise (the idea comes from an earlier voice project).

A segment is junk when it is a stock phrase, a repetition loop, has a high compression ratio, or has both a high
no-speech probability and a low average log-probability. Low confidence alone is kept: the review step asks the
person about it instead.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from momentum.voice.types import Segment

__all__ = ["accept_segments", "has_repetition_loop", "is_stock_phrase"]

NO_SPEECH_MAX = 0.6
LOGPROB_MIN = -1.0
COMPRESSION_MAX = 2.4
MAX_IDENTICAL_IN_ROW = 2
_LOOP_REPEATS = 5

_STOCK = frozenset(
    {
        "thanks for watching",
        "thank you for watching",
        "thanks for watching and see you next time",
        "please subscribe",
        "please subscribe to my channel",
        "subscribe to my channel",
        "like and subscribe",
        "subtitles by the amara.org community",
        "subtitles by the amara org community",
        "transcription by castingwords",
        "you",
        "bye",
        "bye bye",
    }
)
_WORD = re.compile(r"[a-z0-9']+(?:\.[a-z]+)?")


def _norm(text: str) -> str:
    return " ".join(_WORD.findall(text.lower().replace("_", " ")))


def is_stock_phrase(text: str) -> bool:
    return _norm(text).strip(" .") in {_norm(p) for p in _STOCK}


def has_repetition_loop(text: str) -> bool:
    """The same 1 to 3 word group repeated back to back at least five times."""
    words = _norm(text).split()
    for size in (1, 2, 3):
        for start in range(len(words) - size * _LOOP_REPEATS + 1):
            unit = words[start : start + size]
            if all(words[start + k * size : start + (k + 1) * size] == unit for k in range(1, _LOOP_REPEATS)):
                return True
    return False


def _junk(seg: Segment) -> bool:
    text = seg.text.strip()
    if not text:
        return True
    if is_stock_phrase(text) or has_repetition_loop(text):
        return True
    if seg.compression_ratio > COMPRESSION_MAX:
        return True
    return seg.no_speech_prob > NO_SPEECH_MAX and seg.avg_logprob < LOGPROB_MIN


def accept_segments(segments: Iterable[Segment]) -> list[Segment]:
    """The segments worth showing. A segment identical to the two before it is dropped as a loop."""
    kept: list[Segment] = []
    previous = ""
    in_row = 0
    for seg in segments:
        if _junk(seg):
            continue
        norm = _norm(seg.text)
        in_row = in_row + 1 if norm == previous else 1
        previous = norm
        if in_row > MAX_IDENTICAL_IN_ROW:
            continue
        kept.append(seg)
    return kept
