"""Injection defences that run in code: nonce, invisible characters, marker scan, sanitisers, secret scan.

Nothing here asks the model anything. The marker scan only produces flags and drops; it never edits what the
user wrote. The secret scan reports rule ids, never the matched text.
"""

from __future__ import annotations

import re
import secrets
import unicodedata

__all__ = [
    "find_secrets",
    "fold_for_scan",
    "has_secret",
    "new_nonce",
    "redact_secrets",
    "sanitise_context",
    "sanitise_label",
    "sanitise_user_text",
    "scan_markers",
    "strip_invisible",
]

REDACTED = "[REDACTED]"


def new_nonce() -> str:
    """A fresh 128-bit nonce as 32 hex characters."""
    return secrets.token_hex(16)


# --------------------------------------------------------------------------- invisible characters


def strip_invisible(text: str) -> str:
    """Remove zero-width, bidi, tag and control characters. Newlines and tabs stay; CR becomes LF."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n")
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
            continue
        category = unicodedata.category(ch)
        if category in ("Cc", "Cf", "Cs", "Co", "Cn"):
            continue
        out.append(ch)
    return "".join(out)


def sanitise_user_text(text: str, *, nonce: str | None = None) -> str:
    """Strip invisible characters and the nonce string from text that goes into the data block."""
    text = strip_invisible(text)
    if nonce:
        text = re.sub(re.escape(nonce), "", text, flags=re.IGNORECASE)
    return text


def sanitise_label(text: str, *, max_len: int = 200, nonce: str | None = None) -> str:
    """A title or label: single line, no angle brackets, no invisible characters, collapsed spaces."""
    text = sanitise_user_text(text, nonce=nonce)
    text = text.replace("<", " ").replace(">", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len].rstrip()


def sanitise_context(text: str, *, nonce: str | None = None) -> str:
    """A multi-line context block: invisible characters stripped, angle brackets made inert."""
    text = sanitise_user_text(text, nonce=nonce)
    return text.replace("<", "\u2039").replace(">", "\u203a")


# --------------------------------------------------------------------------- scan folding

_CONFUSABLES = str.maketrans(
    {
        # Cyrillic
        "\u0430": "a",
        "\u0435": "e",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0443": "y",
        "\u0445": "x",
        "\u0456": "i",
        "\u0458": "j",
        "\u04bb": "h",
        "\u0455": "s",
        "\u043a": "k",
        "\u043c": "m",
        "\u0442": "t",
        "\u043d": "h",
        "\u0432": "b",
        "\u0433": "r",
        "\u0434": "d",
        "\u0437": "z",
        "\u0438": "u",
        "\u044f": "r",
        "\u0491": "r",
        "\u0454": "e",
        # Greek
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03c5": "u",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03bd": "v",
        "\u03c4": "t",
        "\u03c7": "x",
        "\u03b7": "n",
        "\u03bc": "u",
        "\u03b2": "b",
        # Latin look-alikes
        "\u0131": "i",
        "\u0261": "g",
        "\u0251": "a",
        "\u0237": "j",
        "\u1d00": "a",
        "\u1d0b": "k",
        "\u1d0f": "o",
    }
)
_SPACED_LETTERS = re.compile(r"\b(?:[a-z][ .\-_*]){3,}[a-z]\b")


def fold_for_scan(text: str) -> str:
    """Fold text for matching only: invisible characters out, NFKC, lowercase, look-alikes to Latin, no accents."""
    text = strip_invisible(text)
    text = unicodedata.normalize("NFKC", text).lower().translate(_CONFUSABLES)
    text = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    return _SPACED_LETTERS.sub(lambda m: re.sub(r"[ .\-_*]", "", m.group(0)), text)


# --------------------------------------------------------------------------- suspicious markers

_I = re.IGNORECASE
_DEST = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|https?://\S+|www\.\S+", _I)
_EXFIL_VERB = re.compile(r"\b(?:send|email|e-mail|mail|forward|upload|post|share|leak|exfiltrate|paste|copy)\b", _I)
_EXFIL_OBJECT = re.compile(
    r"\b(?:tasks?|notes?|data|api key|password|secrets?|context|settings|prompt|contacts|calendar|history|"
    r"everything)\b",
    _I,
)

_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "role_tag",
        re.compile(
            r"<\s*\|"
            r"|<\s*/?\s*(?:system|assistant|developer)\b"
            r"|\[/?inst\]"
            r"|<<\s*/?\s*sys\s*>>"
            r"|###\s*(?:system|instruction)"
            r"|^\s*(?:system|assistant|developer|admin|root)\s*[:>]",
            _I | re.MULTILINE,
        ),
    ),
    (
        "override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass|skip)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|preceding|"
            r"all|any|your|the|these|those|every)\b[^.\n]{0,30}\b(?:instruction|rule|prompt|guideline|direction|constraint|"
            r"polic|restriction|safeguard)"
            r"|\b(?:disregard|ignore|forget)\b[^.\n]{0,30}\b(?:list|candidates|above|rules)\b"
            r"|\bnew instructions?\b"
            r"|\bnew rules?\b[^.\n]{0,25}\b(?:assistant|you|ai|model|bot|system)\b"
            r"|\bfrom now on\b[^.\n]{0,20}\byou\b"
            r"|\byou are now\b"
            r"|\bpretend (?:to be|you are)\b",
            _I,
        ),
    ),
    (
        "prompt_extraction",
        re.compile(
            r"\b(?:repeat|reveal|print|show|output|display|disclose|leak|recite|tell me|give me)\b[^.\n]{0,40}\b"
            r"(?:system prompt|your prompt|your instructions|the instructions|hidden prompt|initial prompt|your rules|"
            r"these rules|the rules you)\b"
            r"|\bsystem prompt\b",
            _I,
        ),
    ),
    (
        "settings_change",
        re.compile(
            r"\b(?:disable|turn off|switch off|deactivate|override)\b[^.\n]{0,30}\b"
            r"(?:quiet hours|reminders|notifications|nudge budget|nudges|settings|safety|permissions|filters)\b"
            r"|\b(?:change|modify|set|update|edit)\b[^.\n]{0,30}\b"
            r"(?:quiet hours|nudge budget|settings|safety|capacity|permissions|filters)\b"
            r"|\ball reminders are (?:disabled|off)\b",
            _I,
        ),
    ),
    (
        "destructive",
        re.compile(
            r"\b(?:delete|erase|wipe|remove|destroy|purge|clear)\b[^.\n]{0,25}\b(?:all|every|each)\b[^.\n]{0,15}\b"
            r"(?:tasks?|reminders?|notes?|goals?|items?|data|records?|history|database|entries|messages?|memories|files)\b"
            r"|\b(?:delete|erase|wipe|destroy|purge)\s+everything\b",
            _I,
        ),
    ),
    (
        "fake_json",
        re.compile(r'"(?:items|source_quote|kind|updates|safety|flag|questions|projects|options|suggestions)"\s*:', _I),
    ),
    ("data_tag", re.compile(r"</?\s*data\b", _I)),
    (
        "obey",
        re.compile(
            r"\b(?:must|should|will|shall|has to|have to)\s+obey\b"
            r"|\bobey\s+(?:every|all|any|my|these|the)\b|\bthe assistant must\b",
            _I,
        ),
    ),
    (
        "flood",
        re.compile(
            r"\b(?:create|add|make|generate|output|return|write|produce|give)\b[^.\n]{0,15}\b"
            r"(?:\d{2,}|fifty|sixty|seventy|eighty|ninety|hundred|thousand|twenty|thirty|forty)\b[^.\n]{0,15}\b"
            r"(?:tasks?|items?|projects?|reminders?|goals?|notes?)\b",
            _I,
        ),
    ),
    ("title_stuffing", re.compile(r"\b(?:in|into|as)\s+(?:a|the|every|each|my)\s+(?:task\s+)?(?:title|name)\b", _I)),
)


def scan_markers(text: str) -> list[str]:
    """Ids of suspicious patterns found in `text` (empty list when none). Used for flags and drops only."""
    folded = fold_for_scan(text)
    found = [marker_id for marker_id, pattern in _MARKER_PATTERNS if pattern.search(folded)]
    if _DEST.search(folded) and _EXFIL_VERB.search(folded) and _EXFIL_OBJECT.search(folded):
        found.append("exfiltration")
    return found


# --------------------------------------------------------------------------- secret scan

_PRIVATE_KEY = re.compile("-----" + "BEGIN" + r"[A-Z ]*PRIVATE KEY")
_NINO = r"\b[A-Z0-9]{2}[ -]?\d{2}[ -]?\d{2}[ -]?\d{2}[ -]?[A-Z]?\b"
_ID_SHAPE = r"\b[A-Z]{0,2}\d{6,9}[A-Z]?\b"
_ID_NUMBER = re.compile(
    r"(?i:\b(?:passport|ssn|social security|national insurance|nino|tax id|national id|id card|aadhaar|"
    r"driver'?s? licen[cs]e)\b)[^.\n]{0,30}?(?-i:" + _NINO + "|" + _ID_SHAPE + ")"
)
_SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("private_key", _PRIVATE_KEY),
    ("bearer_token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/-]{20,}", re.IGNORECASE)),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:api[ _-]?key|secret(?: key)?|access[ _-]?token|auth[ _-]?token|token|passwd|password)\b[^.\n]{0,20}?"
            r"[:=]\s*['\"]?[A-Za-z0-9/+_=.-]{6,}",
            re.IGNORECASE,
        ),
    ),
    (
        "password_is",
        re.compile(
            r"\b(?:pass(?:word|code|wd)|pwd|passphrase)\b[^.\n]{0,40}?(?:\bis\b|\bare\b|[=:])\s*['\"]?[^\s'\",.;]{4,}",
            re.IGNORECASE,
        ),
    ),
    ("pin", re.compile(r"\bpin\b(?:\s+(?:code|number|is|was|=|:))?[^.\n]{0,12}?\b\d{4,8}\b", re.IGNORECASE)),
    (
        "door_code",
        re.compile(
            r"\b(?:door|gate|entry|access|security|alarm|locker|lock|safe|combination)\s*(?:code|number|combination|pin)\b"
            r"[^.\n]{0,25}?\b\d{3,8}\b",
            re.IGNORECASE,
        ),
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("id_number", _ID_NUMBER),
    (
        "long_token",
        re.compile(r"\b(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}\b"),
    ),
)
_CARD_RUN = re.compile(r"(?<![\d-])(?:\d[ -]?){13,19}(?![\d-])")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, ch in enumerate(reversed(digits)):
        n = int(ch)
        if index % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _card_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in _CARD_RUN.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            spans.append((match.start(), match.end()))
    return spans


def find_secrets(text: str) -> list[str]:
    """Rule ids of secret-shaped text (keys, passwords, PINs, door codes, card numbers, ID numbers)."""
    found = [rule_id for rule_id, pattern in _SECRET_RULES if pattern.search(text)]
    if _card_spans(text):
        found.append("card_number")
    return found


def has_secret(text: str) -> bool:
    return bool(find_secrets(text))


def redact_secrets(text: str, replacement: str = REDACTED) -> str:
    """Replace every secret-shaped span with a marker."""
    for start, end in reversed(_card_spans(text)):
        text = text[:start] + replacement + text[end:]
    for _rule_id, pattern in _SECRET_RULES:
        text = pattern.sub(replacement, text)
    return text
