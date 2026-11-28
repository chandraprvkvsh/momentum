"""Junk filter: Whisper invents text over silence; those segments must not reach the capture box."""

from __future__ import annotations

import pytest
from voicehelpers import seg

from momentum.voice.junk_filter import accept_segments, has_repetition_loop, is_stock_phrase


@pytest.mark.parametrize(
    "text",
    ["Thanks for watching!", "thank you for watching", " Please subscribe. ", "Subtitles by the Amara.org community"],
)
def test_stock_phrases_are_junk(text: str) -> None:
    assert is_stock_phrase(text)
    assert accept_segments([seg(text)]) == []


def test_real_sentence_containing_a_stock_word_is_kept() -> None:
    s = seg("Remind me to subscribe to the water company newsletter")
    assert not is_stock_phrase(s.text)
    assert accept_segments([s]) == [s]


def test_no_speech_and_low_confidence_together_drop_a_segment() -> None:
    assert accept_segments([seg("blah", logprob=-1.4, no_speech=0.9)]) == []


def test_low_confidence_alone_is_kept_so_the_user_can_check_it() -> None:
    s = seg("ring Blue Fox", logprob=-1.3, no_speech=0.05)
    assert accept_segments([s]) == [s]


def test_high_compression_ratio_is_junk() -> None:
    s = seg("la la la la la la la la")
    bad = type(s)(s.start, s.end, s.text, s.avg_logprob, s.no_speech_prob, 3.1)
    assert accept_segments([bad]) == []


@pytest.mark.parametrize(
    ("text", "loop"),
    [
        ("the the the the the the the", True),
        ("go home go home go home go home go home", True),
        ("call mum and then call dad", False),
        ("one two one two one", False),
    ],
)
def test_repetition_loops(text: str, loop: bool) -> None:
    assert has_repetition_loop(text) is loop


def test_identical_segments_beyond_two_in_a_row_are_dropped() -> None:
    same = [seg("book the van", start=i, end=i + 1) for i in range(5)]
    kept = accept_segments(same)
    assert len(kept) == 2


def test_empty_and_whitespace_segments_are_dropped() -> None:
    assert accept_segments([seg(""), seg("   ")]) == []


def test_order_is_preserved() -> None:
    a, b = seg("first thing", start=0), seg("second thing", start=3)
    assert accept_segments([a, b]) == [a, b]
