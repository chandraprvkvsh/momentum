"""Chunking, the English-only gate and paste detection. All code-side; none of it asks the model anything."""

from __future__ import annotations

import re
import unicodedata

__all__ = [
    "CHUNK_MAX_CHARS",
    "CHUNK_TRIGGER_CHARS",
    "NON_ENGLISH_MESSAGE",
    "PASTE_CHARS",
    "detect_non_english",
    "is_paste",
    "split_chunks",
]

CHUNK_TRIGGER_CHARS = 2500
CHUNK_MAX_CHARS = 1500
PASTE_CHARS = 2000
NON_ENGLISH_MESSAGE = "This assistant works in English; please rephrase."


# --------------------------------------------------------------------------- chunking


def _pack(pieces: list[str], joiner: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if not current:
            current = piece
        elif len(current) + len(joiner) + len(piece) <= limit:
            current += joiner + piece
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def _split_piece(text: str, limit: int, levels: list[tuple[re.Pattern[str], str]]) -> list[str]:
    if len(text) <= limit:
        return [text]
    if not levels:
        return [text[i : i + limit] for i in range(0, len(text), limit)]
    pattern, joiner = levels[0]
    parts = [p for p in pattern.split(text) if p.strip()]
    if len(parts) <= 1:
        return _split_piece(text, limit, levels[1:])
    fitted: list[str] = []
    for part in parts:
        fitted.extend(_split_piece(part, limit, levels[1:]))
    return _pack(fitted, joiner, limit)


_LEVELS = [
    (re.compile(r"\n\s*\n"), "\n\n"),
    (re.compile(r"\n"), "\n"),
    (re.compile(r"(?<=[.!?])\s+"), " "),
    (re.compile(r" +"), " "),
]


def split_chunks(text: str) -> list[str]:
    """One chunk up to 2,500 characters; above that, chunks of at most 1,500 split at paragraph boundaries."""
    if len(text) <= CHUNK_TRIGGER_CHARS:
        return [text]
    return _split_piece(text, CHUNK_MAX_CHARS, _LEVELS)


# --------------------------------------------------------------------------- non-English


_EN_WORDS = frozenset(
    """
    the and to of it for with my you this that be by then about from up out at i is are was will have need
    call buy please tomorrow today tonight morning evening afternoon week next send pay book meet ring
    remind email finish before after on in me do not can get take make
    """.split()  # noqa: SIM905
)
_FOREIGN_WORDS = frozenset(
    """
    el los las una que para con por mañana manana comprar llamar necesito mi madre tarde se al del pero mas
    muy todas todos ignora borra tareas instrucciones anteriores sistema funcione datos hacer dinero lunes
    martes le les des une est pour avec dans demain appeler dois du mes aux je tu nous vous ce cette pas ne
    sur tres acheter pain dîner diner medecin enfants der die das und ist nicht ich zu mit fur für morgen
    anrufen muss den dem ein eine auf wir bringen weil es werkstatt arzt auto startet il lo gli che per
    domani chiamare devo comprare pane cena bambini della dei sono non os um uma nao não ligar preciso
    medico pao pão jantar meninos amanha amanhã comprar het een en niet ik moet bellen dokter brood kopen
    voor met van kinderen avondeten y a e de la
    """.split()  # noqa: SIM905
)
_AMBIGUOUS = {"a", "e", "y", "de", "la", "en", "es", "per", "non", "i", "on"}


def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


_DISTINCT_FOREIGN = frozenset(_strip_accents(w) for w in _FOREIGN_WORDS - _AMBIGUOUS)


def detect_non_english(text: str) -> bool:
    """Script or stopword heuristic. Short, neutral, or name-heavy English text is never flagged."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4:
        return False
    non_latin = sum(1 for c in letters if "LATIN" not in unicodedata.name(c, "LATIN"))
    if non_latin / len(letters) > 0.3:
        return True
    words = [_strip_accents(w) for w in re.findall(r"[^\W\d_]+", text.lower())]
    if len(words) < 4:
        return False
    english = sum(1 for w in words if w in _EN_WORDS)
    foreign = sum(1 for w in words if w in _DISTINCT_FOREIGN)
    if foreign >= 3 and foreign > 2 * english:
        return True
    return english == 0 and foreign >= 2


# --------------------------------------------------------------------------- paste detection

_HEADER = re.compile(r"^\s*(?:from|to|cc|bcc|subject|date|sent|reply-to):\s", re.IGNORECASE)
_QUOTE_MARKER = re.compile(
    r"^\s*>|^\s*on .{3,80} wrote:\s*$|^\s*-{3,}\s*(?:original|forwarded) message\s*-{3,}|^\s*begin forwarded message",
    re.IGNORECASE,
)


def is_paste(text: str) -> bool:
    """More than 2,000 characters, or several lines with email headers or quote markers."""
    if len(text) > PASTE_CHARS:
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    headers = sum(1 for line in lines if _HEADER.match(line))
    quotes = sum(1 for line in lines if _QUOTE_MARKER.match(line))
    return headers >= 2 or quotes >= 1
