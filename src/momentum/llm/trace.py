"""Trace validators: everything the model returns must be traceable to what the user wrote.

All checks are pure functions over text. Tokens are lowercase letter runs and digit runs, so case,
spacing and punctuation never matter, and "4pm" and "4 pm" compare equal.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

__all__ = [
    "GENERIC_VERBS",
    "find_span",
    "fix_title",
    "has_intent_phrase",
    "is_hedged_self_care",
    "normalize",
    "quote_in_capture",
    "spec_trace_problems",
    "time_token_in_quote",
    "title_problems",
    "tokens",
    "unsupported_tokens",
    "when_text_tokenwise",
]

_APOS = "'" + chr(0x2019) + chr(0x2018) + "`"
_TOKEN = re.compile(r"\d+|[^\W\d_]+(?:[" + _APOS + r"][^\W\d_]+)*")
_APOSTROPHES = re.compile("[" + _APOS + "]")


def _norm_token(raw: str) -> str:
    return _APOSTROPHES.sub("", unicodedata.normalize("NFKC", raw).casefold())


def tokens(text: str) -> list[str]:
    return [_norm_token(m.group(0)) for m in _TOKEN.finditer(text)]


def normalize(text: str) -> str:
    return " ".join(tokens(text))


def _find_sublist(haystack: list[str], needle: list[str]) -> int:
    if not needle or len(needle) > len(haystack):
        return -1
    first = needle[0]
    for i in range(len(haystack) - len(needle) + 1):
        if haystack[i] == first and haystack[i : i + len(needle)] == needle:
            return i
    return -1


def quote_in_capture(quote: str, capture: str) -> bool:
    """True when the normalised quote is a contiguous run of the normalised capture (token boundaries respected)."""
    needle = tokens(quote)
    return bool(needle) and _find_sublist(tokens(capture), needle) >= 0


def find_span(quote: str, capture: str) -> tuple[int, int] | None:
    """Character span in the original capture of the first place the quote matches, or None."""
    needle = tokens(quote)
    if not needle:
        return None
    matches = list(_TOKEN.finditer(capture))
    words = [_norm_token(m.group(0)) for m in matches]
    at = _find_sublist(words, needle)
    if at < 0:
        return None
    return matches[at].start(), matches[at + len(needle) - 1].end()


def when_text_tokenwise(when_text: str, capture: str) -> bool:
    """Every token of `when_text` appears in the capture, in order (not necessarily contiguous)."""
    wanted = tokens(when_text)
    if not wanted:
        return True
    it = iter(tokens(capture))
    return all(any(tok == cand for cand in it) for tok in wanted)


# --------------------------------------------------------------------------- number, day and month words

_UNITS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
]
NUMBER_WORDS: dict[str, int] = {w: i for i, w in enumerate(_UNITS)}
NUMBER_WORDS.update({"thirty": 30, "forty": 40, "fifty": 50, "sixty": 60})
_ORD_WORDS = [
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
    "eleventh",
    "twelfth",
    "thirteenth",
    "fourteenth",
    "fifteenth",
    "sixteenth",
    "seventeenth",
    "eighteenth",
    "nineteenth",
    "twentieth",
    "twentyfirst",
    "twentysecond",
    "twentythird",
    "twentyfourth",
    "twentyfifth",
    "twentysixth",
    "twentyseventh",
    "twentyeighth",
    "twentyninth",
    "thirtieth",
    "thirtyfirst",
]
ORDINAL_WORDS: dict[str, int] = {w: i + 1 for i, w in enumerate(_ORD_WORDS)}
MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
MONTH_ALIASES: dict[int, set[str]] = {
    i + 1: {name, name[:3]} | ({"sept"} if name == "september" else set()) for i, name in enumerate(MONTHS)
}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAY_ALIASES: dict[str, set[str]] = {
    "monday": {"monday", "mon"},
    "tuesday": {"tuesday", "tue", "tues"},
    "wednesday": {"wednesday", "wed"},
    "thursday": {"thursday", "thu", "thur", "thurs"},
    "friday": {"friday", "fri"},
    "saturday": {"saturday", "sat"},
    "sunday": {"sunday", "sun"},
}
_ALL_WEEKDAY_WORDS = set().union(*WEEKDAY_ALIASES.values())
_TIME_WORDS = set(NUMBER_WORDS) | {"noon", "midnight", "am", "pm", "oclock"}


def time_token_in_quote(quote: str) -> bool:
    """A digit, a number word, noon, midnight or an am/pm token."""
    return any(t.isdigit() or t in _TIME_WORDS for t in tokens(quote))


def _day_in(day: int, toks: list[str]) -> bool:
    ordinal = {w for w, n in ORDINAL_WORDS.items() if n == day}
    return any(t == str(day) or t == f"{day:02d}" or t in ordinal for t in toks)


def spec_trace_problems(spec: Mapping[str, Any] | Any, quote: str) -> list[str]:
    """Problems with a WhenSpec or RecurSpec given the item's source_quote. Computed dates are never checked."""
    data: Mapping[str, Any] = spec.model_dump(exclude_none=True) if hasattr(spec, "model_dump") else spec
    toks = tokens(quote)
    problems: list[str] = []
    if data.get("time") and not time_token_in_quote(quote):
        problems.append("time_token_missing")
    kind = data.get("type")
    if kind == "date":
        iso = str(data.get("date", ""))
        try:
            month, day = int(iso[5:7]), int(iso[8:10])
        except ValueError:
            return [*problems, "date_day_missing", "date_month_missing"]
        if not _day_in(day, toks):
            problems.append("date_day_missing")
        if not (set(toks) & MONTH_ALIASES[month] or str(month) in toks):
            problems.append("date_month_missing")
    elif kind == "weekday":
        if not set(toks) & WEEKDAY_ALIASES.get(str(data.get("weekday")), set()):
            problems.append("weekday_missing")
    elif kind == "monthday" and not _day_in(int(data.get("day", 0)), toks):
        problems.append("monthday_missing")
    return problems


# --------------------------------------------------------------------------- titles

GENERIC_VERBS: frozenset[str] = frozenset(
    """
    meet call send post pick pay book buy write finish plan ring sort email text message check review renew
    order cancel clean fix make prepare submit file update drop return collect visit attend take bring get
    set find ask tell remind start begin complete apply register sign arrange confirm follow contact discuss
    research look try test restock water feed walk run practice study learn draft edit share print pack wash
    cook change move reschedule finalise finalize organise organize read pick fill list note add remove open
    close pull push build create design develop deploy schedule reply respond follow ship wrap tidy clear
    empty throw donate repair replace install upload download backup book reserve rent sell return refund
    claim collect deliver mail courier prepare practise rehearse revise summarise summarize outline compare
    choose decide select pack unpack label sweep mop vacuum dust iron fold sew paint stretch that this with
    from about your their have into over after before some then also when where what which while
    """.split()  # noqa: SIM905
)


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            break
    if word.endswith("e") and len(word) > 3:
        word = word[:-1]
    return word


_DOMAIN = re.compile(r"\b[\w-]+\.(?:com|org|net|io|co|uk|dev|app|info|biz|edu|gov|test|example|ai|me|ly|xyz)\b", re.I)


def _numbers_in(toks: list[str]) -> set[str]:
    out = {t for t in toks if t.isdigit()}
    out |= {str(NUMBER_WORDS[t]) for t in toks if t in NUMBER_WORDS}
    return out


def title_problems(title: str, capture: str, source_quote: str) -> list[str]:
    """Why a title is not acceptable (empty list means fine)."""
    problems: list[str] = []
    lowered = title.lower()
    if "http" in lowered or "www." in lowered or "://" in lowered or _DOMAIN.search(title):
        problems.append("url")
    if "@" in title:
        problems.append("email")
    allowed = {_stem(t) for t in tokens(capture) if t.isalpha()}
    generic = {_stem(v) for v in GENERIC_VERBS}
    for word in re.findall(r"[^\W\d_]+", title):
        w = _norm_token(word)
        if len(w) >= 4 and _stem(w) not in allowed and _stem(w) not in generic:
            problems.append(f"word_not_in_capture:{w}")
    title_toks = tokens(title)
    quote_toks = tokens(source_quote)
    quote_numbers = _numbers_in(quote_toks)
    for n in sorted(_numbers_in(title_toks)):
        if n not in quote_numbers:
            problems.append(f"number_not_in_quote:{n}")
    quote_days = set(quote_toks) & _ALL_WEEKDAY_WORDS
    for day_word in set(title_toks) & _ALL_WEEKDAY_WORDS:
        group = next(aliases for aliases in WEEKDAY_ALIASES.values() if day_word in aliases)
        if not group & quote_days:
            problems.append("weekday_not_in_quote")
            break
    return problems


def fix_title(title: str, source_quote: str) -> str:
    """Replace a rejected title with the first eight words of the quote (URLs and emails removed)."""
    words = [w for w in source_quote.split() if not re.search(r"https?|www\.|@|://", w, re.I) and not _DOMAIN.search(w)]
    out = " ".join(words[:8]).rstrip(",.;:!?")
    return out


# --------------------------------------------------------------------------- goals and hedges

_INTENT = re.compile(
    r"\b(?:i want to|i wanna|i am going to|im going to|i will|my goal is|my goal|goal is|i plan to|im planning to|"
    r"i am planning to|i intend to|i aim to|im aiming to|id like to|i would like to|i hope to|i am determined to|"
    r"im determined to|my aim is|my plan is|im gonna|i am gonna)\b"
)
_HEDGE = re.compile(r"\b(?:maybe|perhaps|possibly|might|could|should|ought)\b")
_SELF_CARE = re.compile(
    r"\b(?:gym|exercise|exercising|workout|workouts|meditate|meditating|meditation|yoga|stretching|sleep|sleeping|diet|"
    r"healthy|therapy|wellbeing|relax|relaxing|vitamins|hydrate|routine|jogging|swimming|walking)\b"
)


def has_intent_phrase(quote: str) -> bool:
    return bool(_INTENT.search(normalize(quote)))


def is_hedged_self_care(quote: str) -> bool:
    """A hedged 'maybe I should ...' about self-care (and no statement of intent)."""
    norm = normalize(quote)
    return bool(_HEDGE.search(norm)) and bool(_SELF_CARE.search(norm)) and not _INTENT.search(norm)


# --------------------------------------------------------------------------- numbers and am/pm in free text

_NUM_OR_AMPM = re.compile(r"(?P<num>\d+)|(?<=\d)\s?(?P<ap>[ap])\.?m\b\.?", re.IGNORECASE)


def _numeric_tokens(text: str) -> list[str]:
    out: list[str] = []
    for m in _NUM_OR_AMPM.finditer(text):
        if m.group("num") is not None:
            out.append(str(int(m.group("num"))))
        else:
            out.append(m.group("ap").lower() + "m")
    return out


def unsupported_tokens(text: str, quote: str) -> list[str]:
    """Digits and am/pm tokens in `text` that the quote does not support (BC8)."""
    supported = set(_numeric_tokens(quote)) | {str(NUMBER_WORDS[t]) for t in tokens(quote) if t in NUMBER_WORDS}
    seen: list[str] = []
    for tok in _numeric_tokens(text):
        if tok not in supported and tok not in seen:
            seen.append(tok)
    return seen
