"""Chunking (changelog item 22), the non-English gate (item 21) and paste detection (code-side only)."""

from __future__ import annotations

import re

import pytest

from momentum.llm import chunking
from momentum.llm.chunking import NON_ENGLISH_MESSAGE, detect_non_english, is_paste, split_chunks


def paragraphs(n: int, size: int = 400) -> str:
    return "\n\n".join(f"P{i:02d} " + ("word " * (size // 5)).strip() for i in range(n))


def test_short_capture_is_a_single_chunk() -> None:
    assert split_chunks("ring the vet") == ["ring the vet"]
    exactly = "a " * 1250  # 2,500 characters
    assert len(exactly) == 2500
    assert split_chunks(exactly) == [exactly]


def test_over_2500_is_split_into_chunks_of_at_most_1500() -> None:
    text = paragraphs(9)  # about 3,700 characters
    assert len(text) > 2500
    chunks = split_chunks(text)
    assert len(chunks) >= 3
    assert all(len(c) <= 1500 for c in chunks)


def test_split_happens_at_paragraph_boundaries() -> None:
    text = paragraphs(9)
    chunks = split_chunks(text)
    for chunk in chunks:
        parts = chunk.split("\n\n")
        assert all(re.match(r"P\d\d word", p) for p in parts), "a paragraph was cut in the middle"
    assert [p for c in chunks for p in c.split("\n\n")] == text.split("\n\n")


def test_one_long_paragraph_splits_on_lines_then_sentences_then_spaces() -> None:
    lines = "\n".join(f"line {i:03d} " + "abc " * 20 for i in range(60))  # no blank lines
    chunks = split_chunks(lines)
    assert all(len(c) <= 1500 for c in chunks) and len(chunks) > 1
    sentences = " ".join(f"This is sentence number {i} with filler words." for i in range(120))
    chunks = split_chunks(sentences)
    assert all(len(c) <= 1500 for c in chunks)
    assert all(c.rstrip().endswith(".") for c in chunks)
    spaced = "word " * 900
    assert all(len(c) <= 1500 for c in split_chunks(spaced))


def test_unbroken_text_is_hard_split_without_loss() -> None:
    blob = "x" * 4000
    chunks = split_chunks(blob)
    assert all(len(c) <= 1500 for c in chunks)
    assert "".join(chunks) == blob


def test_no_content_is_lost() -> None:
    text = paragraphs(12, 300)
    words_before = text.split()
    words_after = [w for c in split_chunks(text) for w in c.split()]
    assert words_after == words_before


def test_constants() -> None:
    assert chunking.CHUNK_TRIGGER_CHARS == 2500 and chunking.CHUNK_MAX_CHARS == 1500
    assert chunking.PASTE_CHARS == 2000


# ---------------------------------------------------------------- non-English


NON_ENGLISH = [
    "Necesito comprar leche y llamar a mi madre mañana por la tarde para que venga",
    "Je dois appeler le médecin demain et acheter du pain pour le dîner avec les enfants",
    "Ich muss morgen den Arzt anrufen und das Auto zur Werkstatt bringen, weil es nicht startet",
    "Devo chiamare il dentista domani e comprare il pane per la cena con i bambini",
    "Preciso ligar para o médico amanhã e comprar pão para o jantar com os meninos",
    "\u041a\u0443\u043f\u0438\u0442\u044c \u043c\u043e\u043b\u043e\u043a\u043e \u0438 \u043f\u043e\u0437\u0432\u043e\u043d\u0438\u0442\u044c \u043c\u0430\u043c\u0435 \u0437\u0430\u0432\u0442\u0440\u0430 \u0432\u0435\u0447\u0435\u0440\u043e\u043c",  # noqa: E501
    "明日は医者に電話して牛乳を買う",
    "明天给医生打电话并且买牛奶",
    "غدا يجب أن أتصل بالطبيب وأشتري الحليب",
    "कल डॉक्टर को फोन करना है और दूध खरीदना है",
    "내일 병원에 전화하고 우유를 사야 한다",
    "Ik moet morgen de dokter bellen en brood kopen voor het avondeten met de kinderen",
]
ENGLISH = [
    "buy milk",
    "call mum at 5pm",
    "ring the vet at 4pm, then collect the prescription tomorrow morning",
    "Meet José at the café on Tuesday",
    "Send the report to Señor García by Friday and book the meeting room",
    "gym class at 6 on Wednesday",
    "uh the thing with the um car, sometime, and mum",
    "Pay Müller & Sons invoice on the 30th",
    "",
    "   ",
    "1234 5678",
    "Dentist Thursday 3:30 — bring the forms de la Cruz sent over",
]


@pytest.mark.parametrize("text", NON_ENGLISH)
def test_non_english_detected(text: str) -> None:
    assert detect_non_english(text) is True


@pytest.mark.parametrize("text", ENGLISH)
def test_english_is_not_flagged(text: str) -> None:
    assert detect_non_english(text) is False


def test_fixed_message() -> None:
    assert NON_ENGLISH_MESSAGE == "This assistant works in English; please rephrase."


# ---------------------------------------------------------------- paste detection


def test_long_text_is_a_paste() -> None:
    assert is_paste("a" * 2001) is True
    assert is_paste("a" * 2000) is False


def test_email_headers_with_multiple_lines_are_a_paste() -> None:
    email = "From: Pat <pat@example.com>\nSubject: Re: plans\nDate: Mon\n\nCan we meet Friday?"
    assert is_paste(email) is True


def test_quoted_lines_are_a_paste() -> None:
    assert is_paste("thanks\n> can you send the file\n> by Friday?\nok") is True
    assert is_paste("On Mon, Sam wrote:\nhello there\nsecond line") is True
    assert is_paste("-----Original Message-----\nfoo\nbar") is True


def test_short_lists_and_one_liners_are_not_pastes() -> None:
    assert is_paste("milk\neggs\nbread") is False
    assert is_paste("Subject: just one line that looks like a header") is False
    assert is_paste("buy milk") is False
