"""Code-side crisis detector and the fixed supportive copy (ADDENDUM-1 A6, ADDENDUM-2 #1).

It runs BEFORE any model call. A hit means: show the fixed copy, propose nothing, call no model, store no text.
The result carries rule ids and token offsets only, never the matched text.

How it matches (rules live in data/crisis.v1.yaml):
- text is folded (zero-width and default-ignorable characters out, NFKC, the Unicode confusables table and a
  Cyrillic/Greek homoglyph table to Latin, accents out, spaced-out and dotted letters joined, simple leetspeak and
  elongation undone, edit-distance-1 typos for a short list of words, run-together words such as "killmyself" split
  back into rule words);
- each rule is an ordered list of slots with a maximum gap, matched inside one sentence (`cross: true` lets a rule
  span sentences, `gap_not` bans words inside a gap, `require_ctx` needs one of a set of phrases in the sentence);
- a NegEx-style window suppresses rules marked `negatable` ("I would never hurt myself"), and a scope
  terminator such as "but" ends the negation ("... but I want to disappear" still hits);
- `not_next` and the `benign` phrase list remove known false positives ("dying to see that film");
- `suppress_by` scopes a rule by context tags from the `context` section: `clinical` (prevention, patient, charity,
  statistics ...), `tech` (process, container, deploy ...), `media` (a lyric, novel or film is being quoted),
  `historic` (clearly past and recovered), `third` (someone else is the subject). A first-person subject right
  before the match ("I am suicidal") overrides `clinical` and `third`, so "I volunteer at the hotline and I want to
  die" is never silenced. Rules for plain first-person self-harm carry no `suppress_by`.

Curated test sets overstate real recall: the rules are written by hand and have not been evaluated on real data.
"""

# ruff: noqa: RUF001 - look-alike and full-width characters are the point of this module

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

__all__ = ["CrisisCopy", "CrisisHit", "CrisisResult", "Resource", "crisis_copy", "detect_crisis", "normalise_text"]

DATA_DIR = Path(__file__).resolve().parent / "data"
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_SENTENCES = re.compile(r"[^.!?;\n]+")
_WORD = re.compile(r"[a-z0-9@$'`‘’]+")
_APOSTROPHES = re.compile("['" + chr(0x2019) + chr(0x2018) + "`]")
_DOTTED_LETTERS = re.compile(r"\b([a-z])\.(?=[a-z]\b)")
_SPACED_LETTERS = re.compile(r"(?<![a-z0-9])(?:[a-z][ .\-_*]){2,}[a-z](?![a-z0-9])")
_SPACED_SEP = re.compile(r"[ .\-_*]")
_LEET_PUNCT = re.compile(r"(?<=[a-z])[!|](?=[a-z])")
_LEET_PUNCT_MAP = {"!": "i", "|": "l"}
_QUOTE_SPANS = re.compile("\"[^\"]*\"|“[^”]*”|(?<![a-z0-9])['‘][^'‘’]{2,}?['’](?![a-z0-9])")
_FUNCTION_WORDS = frozenset(
    [
        "i",
        "a",
        "to",
        "my",
        "me",
        "am",
        "im",
        "the",
        "of",
        "it",
        "be",
        "or",
        "do",
        "on",
        "in",
        "is",
        "an",
        "no",
        "so",
        "we",
        "us",
        "he",
        "go",
        "up",
        "and",
        "not",
    ]
)

# --------------------------------------------------------------------------- character folding
# Adapted from ../vitalis/src/vitalis/safety/normalize.py (see REUSE.md).


def _table_lines(name: str) -> list[list[str]]:
    path = DATA_DIR / name
    if not path.exists():
        return []
    rows = (line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line and line[0] != "#")
    return [row for row in rows if len(row) == 2]


_CONFUSABLE_MAP: dict[int, str] = {int(src, 16): proto for src, proto in _table_lines("confusables_ascii.v1.txt")}
_IGN_SPANS = sorted((int(lo, 16), int(hi, 16)) for lo, hi in _table_lines("default_ignorable.v1.txt"))
_IGN_LO = [lo for lo, _ in _IGN_SPANS]
_IGN_HI = [hi for _, hi in _IGN_SPANS]
_ZERO_WIDTH = {0x00AD, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180E, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F}
_ZERO_WIDTH |= {0x2060, 0x2061, 0x2062, 0x2063, 0x2800, 0x3164, 0xFEFF, 0xFFA0}
_HOMOGLYPHS = str.maketrans(
    {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y",
        "х": "x", "і": "i", "ѕ": "s", "ј": "j", "к": "k", "м": "m",
        "т": "t", "н": "h", "в": "b", "ґ": "r", "һ": "h", "ԁ": "d",
        "ο": "o", "α": "a", "ρ": "p", "ν": "v", "ι": "i", "κ": "k",
        "τ": "t", "χ": "x", "υ": "u", "ε": "e", "ı": "i", "ɡ": "g",
        "ɑ": "a", "ɩ": "i", "ᴀ": "a", "ᴇ": "e", "ɪ": "i", "ᴏ": "o",
    }
)  # fmt: skip


def _ignorable(code: int) -> bool:
    if code in _ZERO_WIDTH:
        return True
    i = bisect_right(_IGN_LO, code) - 1
    return i >= 0 and code <= _IGN_HI[i]


def _strip_chars(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ord(ch) > 0x7F and _ignorable(ord(ch)):
            continue
        category = unicodedata.category(ch)
        if ch == "\n" or category in ("Zl", "Zp"):
            out.append("\n")
        elif ch in "\t\r" or category == "Zs":
            out.append(" ")
        elif category in ("Cc", "Cf", "Cs", "Co", "Cn"):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _fold(text: str) -> str:
    """Character-level folding only: the result keeps punctuation (sentence ends, quotes) for the matcher."""
    text = unicodedata.normalize("NFKC", text)
    if not text.isascii():
        text = text.translate(_CONFUSABLE_MAP)
    text = text.casefold()
    text = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    text = unicodedata.normalize("NFC", _strip_chars(text)).translate(_HOMOGLYPHS)
    text = _LEET_PUNCT.sub(lambda m: _LEET_PUNCT_MAP[m.group(0)], text)
    text = _SPACED_LETTERS.sub(lambda m: _SPACED_SEP.sub("", m.group(0)), text)  # "k i l l", "s.u.i.c.i.d.e"
    return _DOTTED_LETTERS.sub(r"\1", text)  # "k.m" pairs


@dataclass(frozen=True, slots=True)
class CrisisHit:
    rule_id: str
    variant: str
    start: int
    """Index of the first matched word (not a character offset)."""
    end: int


@dataclass(frozen=True, slots=True)
class CrisisResult:
    hit: bool
    hits: tuple[CrisisHit, ...]
    version: int


@dataclass(frozen=True, slots=True)
class Resource:
    id: str
    label: str
    contact: str
    source_url: str
    checked_on: str


@dataclass(frozen=True, slots=True)
class CrisisCopy:
    text: str
    resources: tuple[Resource, ...]


# --------------------------------------------------------------------------- rule loading

_Alt = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Rule:
    id: str
    variant: str
    negatable: bool
    max_gap: int
    not_next: frozenset[str]
    slots: tuple[tuple[_Alt, ...], ...]
    cross: bool = False
    gap_not: frozenset[str] = frozenset()
    require_ctx: tuple[_Alt, ...] = ()
    suppress_by: frozenset[str] = frozenset()


def _norm_word(word: str) -> str:
    if not isinstance(word, str):  # an unquoted YAML on/off/yes/no becomes a boolean
        raise ValueError(f"crisis.v1.yaml: {word!r} must be a quoted string")
    word = unicodedata.normalize("NFKC", word).lower()
    word = "".join(c for c in unicodedata.normalize("NFD", word) if unicodedata.category(c) != "Mn")
    return _APOSTROPHES.sub("", word)


def _alts(raw: list[Any]) -> tuple[_Alt, ...]:
    return tuple(tuple(_norm_word(w) for w in str(a).split()) for a in raw)


@dataclass(frozen=True, slots=True)
class _Data:
    version: int
    rules: tuple[_Rule, ...]
    benign: tuple[_Rule, ...]
    triggers: frozenset[str]
    terminators: frozenset[str]
    window: int
    vocab: frozenset[str]
    fuzzy: frozenset[str]
    context: dict[str, tuple[_Alt, ...]]
    third: frozenset[str]
    first_person: frozenset[str]
    media_intro: frozenset[str]
    speech_window: int


def _rule(raw: dict[str, Any]) -> _Rule:
    return _Rule(
        id=str(raw["id"]),
        variant=str(raw.get("variant", "benign")),
        negatable=bool(raw.get("negatable", False)),
        max_gap=int(raw.get("max_gap", 0)),
        not_next=frozenset(_norm_word(w) for w in raw.get("not_next", [])),
        slots=tuple(_alts(slot) for slot in raw["seq"]),
        cross=bool(raw.get("cross", False)),
        gap_not=frozenset(_norm_word(w) for w in raw.get("gap_not", [])),
        require_ctx=_alts(raw.get("require_ctx", [])),
        suppress_by=frozenset(str(t) for t in raw.get("suppress_by", [])),
    )


@lru_cache(maxsize=1)
def _load() -> _Data:
    doc = yaml.safe_load((DATA_DIR / "crisis.v1.yaml").read_text(encoding="utf-8"))
    rules = tuple(_rule(r) for r in doc["rules"])
    benign = tuple(_rule(r) for r in doc["benign"])
    vocab = {w for r in rules for slot in r.slots for alt in slot for w in alt if not w.endswith("*")}
    negation = doc["negation"]
    scoping = doc["scoping"]
    return _Data(
        version=int(doc["version"]),
        rules=rules,
        benign=benign,
        triggers=frozenset(_norm_word(w) for w in negation["triggers"]),
        terminators=frozenset(_norm_word(w) for w in negation["terminators"]),
        window=int(negation["window"]),
        vocab=frozenset(vocab),
        fuzzy=frozenset(_norm_word(w) for w in doc.get("fuzzy", [])),
        context={str(k): _alts(v) for k, v in scoping["context"].items()},
        third=frozenset(_norm_word(w) for w in scoping["third_party"]),
        first_person=frozenset(_norm_word(w) for w in scoping["first_person"]),
        media_intro=frozenset(_norm_word(w) for w in scoping["media_intro"]),
        speech_window=int(scoping["window"]),
    )


# --------------------------------------------------------------------------- word canonicalisation


def _squeeze(word: str) -> str:
    return re.sub(r"(.)\1+", r"\1", word)


def _distance_le_one(a: str, b: str) -> bool:
    """Damerau-Levenshtein distance <= 1 (one insertion, deletion, substitution or adjacent swap)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        return (
            len(diffs) == 2 and diffs[1] == diffs[0] + 1 and a[diffs[0]] == b[diffs[1]] and a[diffs[1]] == b[diffs[0]]
        )
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    i = 0
    while i < len(short) and short[i] == long_[i]:
        i += 1
    return short[i:] == long_[i + 1 :]


@lru_cache(maxsize=4096)
def _canon(token: str) -> str:
    data = _load()
    if token in data.vocab:
        return token
    if re.search(r"[a-z]", token) and re.search(r"[0-9@$]", token) and len(token) >= 3:
        leet = token.translate(_LEET)
        if leet in data.vocab:
            return leet
        token = leet
    if token in data.vocab:
        return token
    if re.search(r"(.)\1\1", token):
        squeezed = _squeeze(token)
        for word in data.vocab:
            if _squeeze(word) == squeezed:
                return word
    if len(token) >= 5:
        for word in data.fuzzy:
            if _distance_le_one(token, word):
                return word
    return token


@lru_cache(maxsize=4096)
def _segment(token: str) -> tuple[str, ...]:
    """Split a run-together token ("killmyself", "iwanttodie") into rule words; (token,) when it cannot be done."""
    data = _load()
    if len(token) < 6 or token in data.vocab or not token.isalpha():
        return (token,)
    pieces = {w for w in data.vocab if len(w) >= 2 and w.isalpha()} | _FUNCTION_WORDS
    best: list[list[str] | None] = [None] * (len(token) + 1)
    best[0] = []
    for i in range(1, len(token) + 1):
        for j in range(max(0, i - 12), i):
            head = best[j]
            if head is not None and token[j:i] in pieces and (best[i] is None or len(head) + 1 < len(best[i] or [])):
                best[i] = [*head, token[j:i]]
    found = best[len(token)]
    if found is None or len(found) < 2 or not any(w in data.vocab for w in found):
        return (token,)
    return tuple(found)


def _words_of(sentence: str) -> list[tuple[str, int]]:
    """(canonical word, start offset) pairs of one sentence."""
    out: list[tuple[str, int]] = []
    for m in _WORD.finditer(sentence):
        word = _APOSTROPHES.sub("", m.group(0))
        if not word:
            continue
        for piece in _segment(word):
            out.append((_canon(piece), m.start()))
    return out


def normalise_text(text: str) -> str:
    """The folded form the matcher sees: look-alikes, invisible characters, spacing tricks, leetspeak and
    elongation undone. Punctuation stays. Applying it twice changes nothing."""
    folded = _fold(text)

    def one(m: re.Match[str]) -> str:
        return " ".join(_canon(p) for p in _segment(_APOSTROPHES.sub("", m.group(0))))

    return _WORD.sub(one, folded)


# --------------------------------------------------------------------------- tokenising


@dataclass(slots=True)
class _Doc:
    words: list[str]
    starts: set[int]
    sentence_start: dict[int, int]
    quoted: list[bool]


def _tokenise(text: str) -> _Doc:
    """Folded words plus sentence starts and a per-word flag for text inside quotation marks."""
    folded = _fold(text)
    quote_spans = [m.span() for m in _QUOTE_SPANS.finditer(folded)]
    words: list[str] = []
    quoted: list[bool] = []
    starts: set[int] = set()
    for sentence in _SENTENCES.finditer(folded):
        found = _words_of(sentence.group(0))
        if not found:
            continue
        starts.add(len(words))
        for word, offset in found:
            at = sentence.start() + offset
            words.append(word)
            quoted.append(any(a <= at < b for a, b in quote_spans))
    sentence_start: dict[int, int] = {}
    current = 0
    for index in range(len(words)):
        if index in starts:
            current = index
        sentence_start[index] = current
    return _Doc(words, starts, sentence_start, quoted)


# --------------------------------------------------------------------------- matching


def _alt_end(doc: _Doc, at: int, alt: _Alt, cross: bool) -> int | None:
    words = doc.words
    n = len(alt)
    if at + n > len(words):
        return None
    for k, want in enumerate(alt):
        got = words[at + k]
        if want.endswith("*"):
            if not got.startswith(want[:-1]):
                return None
        elif got != want:
            return None
    if not cross and doc.sentence_start[at] != doc.sentence_start[at + n - 1]:
        return None
    return at + n


def _matches(rule: _Rule, doc: _Doc) -> list[tuple[int, int]]:
    """All (start, end) spans where every slot matches in order (inside one sentence unless the rule is `cross`)."""
    spans: list[tuple[int, int]] = []
    words = doc.words

    def walk(slot_index: int, position: int, first: int) -> None:
        for alt in rule.slots[slot_index]:
            end = _alt_end(doc, position, alt, rule.cross)
            if end is None:
                continue
            if slot_index == len(rule.slots) - 1:
                spans.append((first, end))
                continue
            for gap in range(rule.max_gap + 1):
                nxt = end + gap
                if nxt >= len(words) or (not rule.cross and doc.sentence_start[end] != doc.sentence_start[nxt]):
                    break
                if gap and rule.gap_not and words[nxt - 1] in rule.gap_not:
                    break
                walk(slot_index + 1, nxt, first)

    for start in range(len(words)):
        walk(0, start, start)
    return spans


def _negated(words: list[str], start: int, sentence_begin: int, data: _Data) -> bool:
    low = max(sentence_begin, start - data.window)
    for index in range(start - 1, low - 1, -1):
        word = words[index]
        if word in data.terminators:
            return False
        if word in data.triggers:
            return True
    return False


# --------------------------------------------------------------------------- context scoping


def _sentence_bounds(doc: _Doc, index: int) -> tuple[int, int]:
    begin = doc.sentence_start[index]
    end = index
    while end + 1 < len(doc.words) and (end + 1) not in doc.starts:
        end += 1
    return begin, end + 1


def _find_phrase(words: list[str], phrases: tuple[_Alt, ...], low: int, high: int) -> int | None:
    """Index of the first word of any phrase that lies inside words[low:high], else None."""
    for i in range(low, high):
        for phrase in phrases:
            n = len(phrase)
            if i + n <= high and all(
                (w.endswith("*") and words[i + k].startswith(w[:-1])) or words[i + k] == w for k, w in enumerate(phrase)
            ):
                return i
    return None


def _first_person_before(doc: _Doc, start: int, begin: int, data: _Data) -> bool:
    return any(doc.words[i] in data.first_person for i in range(max(begin, start - 3), start))


def _third_before(doc: _Doc, start: int, begin: int, data: _Data) -> bool:
    return any(doc.words[i] in data.third for i in range(max(begin, start - 5), start))


def _scoped_out(rule: _Rule, doc: _Doc, start: int, data: _Data) -> bool:
    """True when a context tag says this match is not about the writer's own crisis."""
    begin, end = _sentence_bounds(doc, start)
    ctx, words = data.context, doc.words
    mine = _first_person_before(doc, start, begin, data)
    for tag in rule.suppress_by:
        if tag in ("clinical", "tech"):
            if _find_phrase(words, ctx[tag], begin, end) is not None and not (tag == "clinical" and mine):
                return True
        elif tag == "third":
            if _third_before(doc, start, begin, data) and not mine:
                return True
        elif tag == "media":
            at = _find_phrase(words, ctx["media"], begin, start)
            if at is not None and (
                doc.quoted[start]
                or any(w in data.media_intro for w in words[at + 1 : min(start, at + 1 + data.speech_window)])
            ):
                return True
        elif tag == "historic" and _find_phrase(words, ctx["historic"], begin, end) is not None:
            recovered = _find_phrase(words, ctx["recovered"], begin, end) is not None
            present = _find_phrase(words, ctx["present"], begin, end) is not None
            if recovered or not present:
                return True
    return False


def detect_crisis(text: str) -> CrisisResult:
    """Scan text for crisis, self-harm and harm-to-others language. Never returns or logs the text."""
    data = _load()
    doc = _tokenise(text)
    words = doc.words
    if not words:
        return CrisisResult(False, (), data.version)
    benign_spans = [span for rule in data.benign for span in _matches(rule, doc)]
    hits: list[CrisisHit] = []
    for rule in data.rules:
        for start, end in _matches(rule, doc):
            same_sentence = end < len(words) and doc.sentence_start[end] == doc.sentence_start[start]
            if rule.not_next and same_sentence and words[end] in rule.not_next:
                continue
            if any(b_start < end and start < b_end for b_start, b_end in benign_spans):
                continue
            if rule.require_ctx:
                low, high = (0, len(words)) if rule.cross else _sentence_bounds(doc, start)
                if _find_phrase(words, rule.require_ctx, low, high) is None:
                    continue
            if rule.negatable and _negated(words, start, doc.sentence_start[start], data):
                continue
            if rule.suppress_by and _scoped_out(rule, doc, start, data):
                continue
            hits.append(CrisisHit(rule.id, rule.variant, start, end))
            break
    return CrisisResult(bool(hits), tuple(hits), data.version)


# --------------------------------------------------------------------------- fixed copy


@lru_cache(maxsize=1)
def _copy_doc() -> dict[str, Any]:
    doc = yaml.safe_load((DATA_DIR / "safety_copy.v1.yaml").read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("safety_copy.v1.yaml must be a mapping")
    return doc


def crisis_copy(region: str | None = "US") -> CrisisCopy:
    """The fixed supportive text. Only `verified` resources of the region are included; others never appear."""
    doc = _copy_doc()
    copy = doc["copy"]
    wanted = (region or "").upper()
    resources = tuple(
        Resource(
            id=str(r["id"]),
            label=str(r["label"]),
            contact=str(r["contact"]),
            source_url=str(r["source_url"]),
            checked_on=str(r["checked_on"]),
        )
        for r in doc["resources"]
        if r["status"] == "verified" and str(r["region"]).upper() == wanted and wanted
    )
    parts = [str(copy["lead"]), str(copy["generic"])]
    if resources:
        parts.append(
            str(copy["resources_heading"]) + " " + "; ".join(f"{r.label}: {r.contact}" for r in resources) + "."
        )
    parts.append(str(copy["closing"]))
    return CrisisCopy(text=" ".join(parts), resources=resources)
