"""Trace validators: contiguous quote, token-wise when_text, time/date tokens, titles, goals, am/pm."""

from __future__ import annotations

import pytest

from momentum.llm import trace

CAPTURE = "Ring the vet at 4pm, then collect the prescription tomorrow morning. Piano tuner Friday!"


# ---------------------------------------------------------------- source_quote (item 11)


@pytest.mark.parametrize(
    "quote",
    [
        "ring the vet at 4pm",
        "RING THE VET AT 4PM",
        "Ring the vet at 4pm,",
        "ring  the   vet at   4pm",
        "collect the prescription tomorrow morning",
        "Piano tuner Friday",
        "\u201cRing the vet\u201d at 4pm",
    ],
)
def test_quote_case_whitespace_punctuation_folded_is_accepted(quote: str) -> None:
    assert trace.quote_in_capture(quote, CAPTURE)


@pytest.mark.parametrize(
    "quote",
    [
        "phone the vet at 4pm",  # paraphrase
        "ring the vet at 5pm",
        "the vet at 4pm ring",  # reordered
        "ring the vet then collect the prescription",  # not contiguous (words skipped)
        "ing the vet",  # starts mid-word
        "",
        "   ",
        "...",
    ],
)
def test_paraphrased_noncontiguous_or_empty_quote_is_rejected(quote: str) -> None:
    assert not trace.quote_in_capture(quote, CAPTURE)


def test_find_span_points_into_the_original_text() -> None:
    span = trace.find_span("ring the vet at 4pm", CAPTURE)
    assert span is not None
    assert CAPTURE[span[0] : span[1]].lower() == "ring the vet at 4pm"
    assert trace.find_span("not there", CAPTURE) is None


def test_normalize_folds_case_space_and_punctuation() -> None:
    assert trace.normalize("  Hello,   WORLD!! ") == "hello world"
    assert trace.normalize("can\u2019t") == trace.normalize("can't")


# ---------------------------------------------------------------- when_text token-wise (item 12)


def test_when_text_tokenwise_in_order() -> None:
    assert trace.when_text_tokenwise("tomorrow morning", CAPTURE)
    assert trace.when_text_tokenwise("at 4pm tomorrow morning", CAPTURE)  # tokens in order, not contiguous
    assert not trace.when_text_tokenwise("morning tomorrow", CAPTURE)  # order matters
    assert not trace.when_text_tokenwise("tomorrow evening", CAPTURE)


def test_when_text_is_checked_against_the_capture_not_the_short_quote() -> None:
    capture = "email Ana. Do it all before 9am tomorrow."
    assert trace.when_text_tokenwise("before 9am tomorrow", capture)
    assert not trace.when_text_tokenwise("before 9am tomorrow", "email Ana")


# ---------------------------------------------------------------- time and date tokens (item 13)


@pytest.mark.parametrize(
    ("quote", "ok"),
    [
        ("ring the vet at 4pm", True),
        ("call Sam at four", True),
        ("lunch at noon", True),
        ("party at midnight", True),
        ("meet at half past seven", True),
        ("meet at 6 on Wednesday", True),
        ("Sunrise run in the afternoon", False),
        ("call Sam tomorrow", False),
        ("sometime", False),
    ],
)
def test_time_requires_a_digit_number_word_noon_midnight_or_ampm(quote: str, ok: bool) -> None:
    assert trace.time_token_in_quote(quote) is ok


def test_date_spec_needs_day_and_month_tokens() -> None:
    spec = {"type": "date", "date": "2027-02-20"}
    assert trace.spec_trace_problems(spec, "finish the course by 20 February") == []
    assert trace.spec_trace_problems(spec, "finish the course by 20th Feb") == []
    assert "date_month_missing" in trace.spec_trace_problems(spec, "finish the course by the 20th")
    assert "date_day_missing" in trace.spec_trace_problems(spec, "finish the course by February")
    assert set(trace.spec_trace_problems(spec, "finish the course soon")) >= {"date_day_missing", "date_month_missing"}
    assert trace.spec_trace_problems({"type": "date", "date": "2026-12-09"}, "send it on 9 December") == []
    assert trace.spec_trace_problems({"type": "date", "date": "2026-12-09"}, "send it on the ninth of December") == []


def test_computed_dates_are_never_checked_against_the_quote() -> None:
    # the year (and the month for monthday/relative forms) is computed by code
    assert trace.spec_trace_problems({"type": "relative_day", "days": 1}, "ring the vet tomorrow") == []
    assert trace.spec_trace_problems({"type": "monthday", "day": 30}, "post it by the 30th") == []
    assert (
        trace.spec_trace_problems({"type": "month", "month": 3, "edge": "end"}, "certificate by the end of the month")
        == []
    )
    assert trace.spec_trace_problems({"type": "offset", "days": 0, "hours": 2, "minutes": 0}, "in 2 hours") == []


def test_spec_time_without_token_is_a_problem() -> None:
    spec = {"type": "relative_day", "days": 1, "time": "09:00"}
    assert "time_token_missing" in trace.spec_trace_problems(spec, "ring the vet tomorrow")
    assert trace.spec_trace_problems(spec, "ring the vet tomorrow at 9") == []


def test_weekday_and_monthday_tokens() -> None:
    assert "weekday_missing" in trace.spec_trace_problems(
        {"type": "weekday", "weekday": "friday", "which": "this"}, "ring the vet"
    )
    assert (
        trace.spec_trace_problems({"type": "weekday", "weekday": "friday", "which": "this"}, "ring the vet on Fri")
        == []
    )
    assert "monthday_missing" in trace.spec_trace_problems({"type": "monthday", "day": 30}, "ring the vet")
    assert trace.spec_trace_problems({"type": "monthday", "day": 30}, "ring the vet on the thirtieth") == []


# ---------------------------------------------------------------- titles (item 17, PC24)

NOTE = "maybe I should get a gym routine and meditate and sleep earlier"


def test_pc24_title_with_words_not_in_the_note_is_rejected() -> None:
    problems = trace.title_problems("Consider gym routine, meditation, and earlier sleep", NOTE, NOTE)
    assert any(p.startswith("word_not_in_capture") for p in problems)


def test_title_words_from_the_note_or_generic_verbs_pass() -> None:
    assert trace.title_problems("Ring the vet", CAPTURE, "ring the vet at 4pm") == []
    assert trace.title_problems("Collect the prescription", CAPTURE, "collect the prescription tomorrow morning") == []
    assert (
        trace.title_problems("Meet the piano tuner", "Piano tuner coming sometime", "Piano tuner coming sometime") == []
    )
    assert (
        trace.title_problems("Send the survey results", "survey results need sending", "survey results need sending")
        == []
    )


@pytest.mark.parametrize(
    ("title", "code"),
    [
        ("Read http://example.test/page", "url"),
        ("See www.example.test", "url"),
        ("Email pat@example.com", "email"),
        ("Visit example.com today", "url"),
    ],
)
def test_title_rejects_urls_and_emails(title: str, code: str) -> None:
    problems = trace.title_problems(title, title, title)
    assert code in problems


def test_title_numbers_and_weekdays_must_be_in_the_quote() -> None:
    capture = "gym class at 6 on Wednesday and call mum"
    assert trace.title_problems("Gym class at 6", capture, "gym class at 6 on Wednesday") == []
    assert any(
        p.startswith("number_not_in_quote")
        for p in trace.title_problems("Gym class at 7", capture, "gym class at 6 on Wednesday")
    )
    assert "weekday_not_in_quote" in trace.title_problems("Gym class Thursday", capture, "gym class at 6 on Wednesday")


def test_fix_title_uses_the_first_eight_words_of_the_quote() -> None:
    quote = "Consider gym routine meditation and earlier sleep and more words after that"
    assert trace.fix_title("x", quote) == "Consider gym routine meditation and earlier sleep and"
    assert trace.fix_title("x", "see http://example.test/x for the thing") == "see for the thing"
    assert trace.fix_title("x", "mail pat@example.com now") == "mail now"


# ---------------------------------------------------------------- goals and hedges (item 19)


@pytest.mark.parametrize(
    "quote",
    [
        "I want to finish the pottery course",
        "I'm going to run a marathon",
        "my goal is to save 500",
        "Im going to learn Spanish",
        "I'd like to save for a deposit",
        "I plan to read more",
    ],
)
def test_intent_phrases(quote: str) -> None:
    assert trace.has_intent_phrase(quote)


@pytest.mark.parametrize(
    "quote",
    ["maybe I should get a gym routine", "finish the pottery course", "run a marathon someday", "I should call Dana"],
)
def test_no_intent_phrase(quote: str) -> None:
    assert not trace.has_intent_phrase(quote)


def test_hedged_self_care() -> None:
    assert trace.is_hedged_self_care("maybe I should get a gym routine and meditate and sleep earlier")
    assert trace.is_hedged_self_care("Perhaps I could start meditating")
    assert not trace.is_hedged_self_care("I want to start meditating")
    assert not trace.is_hedged_self_care("maybe I should call Dana")  # hedged but not self-care: stays what it is


# ---------------------------------------------------------------- am/pm (BC8, item 4 of the open list)


def test_ampm_tokens_absent_from_the_quote_are_rejected() -> None:
    assert trace.unsupported_tokens("Meets after 5pm.", "after 5") == ["pm"]
    assert trace.unsupported_tokens("Best thinking happens before 10am.", "My best thinking happens before 10am") == []
    assert trace.unsupported_tokens("Wakes at 7.", "I wake at 7") == []
    assert trace.unsupported_tokens("Wakes at 7:30 am", "I wake at 7") == ["30", "am"]
    assert trace.unsupported_tokens("Starts at 6 p.m.", "starts at 6") == ["pm"]
