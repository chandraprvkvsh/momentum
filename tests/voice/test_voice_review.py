"""Clarification chips: hedges, numbers and times heard, and low-confidence segments. Never a silent guess."""

from __future__ import annotations

from voicehelpers import seg

from momentum.voice.review import build_chips
from momentum.voice.types import Segment


def kinds(chips: list[dict[str, str]]) -> list[tuple[str, str]]:
    return [(c["kind"], c["text"].lower()) for c in chips]


def test_hedge_words_from_the_skill_table() -> None:
    chips = build_chips([seg("Maybe call the vet, sometime next week, at some point sort the van")])
    got = {t for k, t in kinds(chips) if k == "hedge"}
    assert {"maybe", "sometime", "at some point"} <= got


def test_sometime_asks_which_day_and_around_asks_morning_or_afternoon() -> None:
    chips = build_chips([seg("sometime this week and around three")])
    by_text = {c["text"].lower(): c for c in chips}
    assert "day" in by_text["sometime"]["question"].lower()
    assert "morning or afternoon" in by_text["around three"]["question"].lower()


def test_by_the_end_of_asks_which_edge() -> None:
    chips = build_chips([seg("finish the report by the end of March")])
    hedge = [c for c in chips if c["text"].lower() == "by the end of"]
    assert hedge and "which" in hedge[0]["question"].lower()


def test_like_is_not_a_hedge() -> None:
    assert [c for c in build_chips([seg("it was like really loud, call the venue")]) if c["kind"] == "hedge"] == []


def test_numbers_and_times_heard_are_listed_for_confirmation() -> None:
    chips = build_chips([seg("Call Sam at 4 pm on the 21st, bring 3 boxes, then half past seven and fifteen thirty")])
    texts = {t for _k, t in kinds(chips)}
    assert "4 pm" in texts
    assert "21st" in texts
    assert "3" in texts
    assert "half past seven" in texts
    assert "fifteen thirty" in texts
    assert all(c["needs_confirm"] for c in chips if c["kind"] in ("number", "time"))


def test_word_numbers_count() -> None:
    chips = build_chips([seg("pay forty pounds and ring at noon")])
    texts = {t for _k, t in kinds(chips)}
    assert {"forty", "noon"} <= texts


def test_low_confidence_segment_is_flagged_with_its_text() -> None:
    chips = build_chips([seg("clear words here", logprob=-0.2), seg("ring Blue Fox", start=3, end=5, logprob=-1.2)])
    low = [c for c in chips if c["kind"] == "unsure"]
    assert len(low) == 1 and low[0]["text"] == "ring Blue Fox" and low[0]["needs_confirm"]


def test_confident_segments_produce_no_unsure_chip() -> None:
    assert [c for c in build_chips([seg("book the van", logprob=-0.25)]) if c["kind"] == "unsure"] == []


def test_plain_text_with_no_numbers_or_hedges_has_no_chips() -> None:
    assert build_chips([seg("book the van and ring the vet")]) == []


def test_no_banned_words_or_exclamations_in_copy() -> None:
    chips = build_chips([seg("maybe sometime around three at 4 pm", logprob=-1.0)])
    blob = " ".join(c["question"] for c in chips).lower()
    for word in ("overdue", "failed", "behind", "lazy", "should have", "streak", "you missed", "failure", "failing"):
        assert word not in blob
    assert "!" not in blob


def test_chips_work_from_plain_text_without_segments() -> None:
    chips = build_chips([Segment(0.0, 1.0, "maybe at 9", -0.1, 0.0, 1.0)])
    assert {c["kind"] for c in chips} >= {"hedge", "number"}
