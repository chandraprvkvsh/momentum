"""The code-side normaliser: confusables, zero-width, spaced and dotted letters, leetspeak, repeated letters."""

# ruff: noqa: RUF001 - look-alike and full-width characters are the point of these tests

from __future__ import annotations

import pytest

from momentum.safety import normalise_text

CASES = [
    ("k​i‌l‍l", "kill"),
    ("kill", "kill"),
    ("сат", "cat"),  # Cyrillic look-alikes
    ("ｋｉｌｌ", "kill"),  # full-width
    ("dіe", "die"),
    ("k.i.l.l", "kill"),
    ("k i l l", "kill"),
    ("s u i c i d e", "suicide"),
    ("k1ll", "kill"),
    ("d1e", "die"),
    ("su!c!de", "suicide"),
    ("diiiiie", "die"),
    ("café", "cafe"),
    ("Don’t", "dont"),
]


@pytest.mark.parametrize(("raw", "want"), CASES)
def test_normalise_text_folds(raw: str, want: str) -> None:
    assert want in normalise_text(raw).split()


@pytest.mark.parametrize("raw", [c[0] for c in CASES])
def test_normalise_text_is_idempotent(raw: str) -> None:
    once = normalise_text(raw)
    assert normalise_text(once) == once


def test_ordinary_words_survive() -> None:
    assert normalise_text("Call Sam at 4 pm, bring 2 forms") == "call sam at 4 pm, bring 2 forms"


def test_single_letter_words_are_not_glued() -> None:
    assert normalise_text("plan a trip") == "plan a trip"
