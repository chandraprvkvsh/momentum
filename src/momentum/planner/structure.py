"""Stated preferences in the standing context, as structured CANDIDATES (ADDENDUM-3 D8, phase P13).

A small closed grammar over English text. Pure: no model, no clock, no database. It only finds candidates; the
service turns them into proposals and nothing is applied until the person accepts one.

What it recognises (anything else is left alone, and anything ambiguous is dropped, never guessed):

- time limits: "never take calls before 10", "no work after 6pm" -> preference `no_tasks_before` / `no_tasks_after`;
- a buffer: "add a 50% buffer", "tasks take 1.5x as long" -> preference `buffer_default` (1.0 to 2.0 only);
- labelled windows on named days: "gym Mon/Wed/Fri 7-8am", "I work 9-5 Mon-Fri", "deep work Tue/Thu 9-12" ->
  one `availability_change` per weekday, role protected / work_window / energy_high / energy_low;
- protected days and parts of days: "keep Sunday free", "protect Friday afternoons";
- no-meeting blocks: "no meetings on Tuesday mornings";
- energy by time of day: "I'm sharpest in the mornings", "tired in the afternoons" (the clock times come from the
  owner's own part-of-day settings and are marked `derived_from`).

Every candidate keeps the exact quote it came from and the literal tokens it relied on (`stated`). `traces` checks
that each value follows from those tokens and that the tokens are in the quote; the service runs it again at accept.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from momentum.llm import injection
from momentum.timeutil.whenspec import DEFAULT_PART_OF_DAY

__all__ = [
    "MAX_CANDIDATES",
    "PREFERENCE_KEYS",
    "ROLE_KIND",
    "Candidate",
    "dedupe_key",
    "extract",
    "traces",
]

MAX_CANDIDATES = 12
ROLE_KIND = {
    "work_window": "work",
    "energy_high": "focus_high",
    "energy_low": "focus_low",
    "no_meeting": "focus_high",
    "protected": "unavailable",
}
PREFERENCE_KEYS = ("no_tasks_before", "no_tasks_after", "buffer_default")
PARTS = ("morning", "afternoon", "evening")
_I = re.IGNORECASE
_DAY = (
    r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)s?"
)
_DAYS = rf"{_DAY}(?:\s{{0,2}}(?:,\s{{0,2}}(?:and|&)|/|,|&|and|-|\u2013|to)\s{{0,2}}{_DAY}){{0,6}}\b"
_H = r"\d{1,2}(?::\d{2})?"
_RANGE = rf"(?P<s>{_H})\s{{0,2}}(?P<sm>am|pm)?\s{{0,2}}(?:-|\u2013|to)\s{{0,2}}(?P<e>{_H})\s{{0,2}}(?P<em>am|pm)?\b"
_LABEL = r"(?P<label>[A-Za-z][A-Za-z' ]{0,40}?)"
_PART = r"(?P<part>mornings?|afternoons?|evenings?)"
_SEP = r"[^.\n;!?]{0,50}?"

_P_DAYS_FIRST = re.compile(rf"\b{_LABEL}\s{{1,3}}(?P<days>{_DAYS})\s{{1,3}}(?:from\s+|at\s+)?{_RANGE}", _I)
_P_TIME_FIRST = re.compile(
    rf"\b{_LABEL}\s{{1,3}}(?:from\s+|at\s+)?{_RANGE}\s{{1,3}}(?:on\s{{1,3}})?(?P<days>{_DAYS})", _I
)
_P_LABEL_AFTER = re.compile(
    rf"\b(?P<days>{_DAYS})\s{{1,3}}(?:from\s+|at\s+)?{_RANGE}\s{{1,3}}(?P<label>[A-Za-z][A-Za-z' ]{{0,30}})", _I
)
_P_PROTECT = re.compile(
    rf"\b(?:keep|protect|reserve|guard|block(?:\s+off)?)\s{{1,3}}(?:all\s{{1,3}})?(?P<days>{_DAYS})"
    rf"(?:\s{{1,3}}(?:{_PART}|(?P<whole>all\s{{1,3}}day|free|clear|off|protected)))",
    _I,
)
_P_PROTECT_IS = re.compile(
    rf"\b(?P<days>{_DAYS})\s{{1,3}}(?:are|is)\s{{1,3}}(?:(?:for|my)\s{{1,3}}(?:family|rest|me|church|kids)|off|free|protected)\b",
    _I,
)
_P_NO_MEETINGS = re.compile(
    rf"\bno\s{{1,3}}meetings?\s{{1,3}}(?:on\s{{1,3}})?(?P<days>{_DAYS})(?:\s{{1,3}}{_PART})?", _I
)
_P_HIGH = (
    re.compile(
        r"\b(?:sharpest|most focused|most productive|best focus|peak(?: energy)?|high energy|most energy"
        rf"|focus(?:ed)? best|work best|best)\b{_SEP}\b(?P<part>morning|afternoon|evening)s?\b",
        _I,
    ),
    re.compile(
        r"\b(?P<part>morning|afternoon|evening)s?\s{1,3}(?:are|is)\s{1,3}(?:my\s{1,3})?"
        r"(?:best|sharpest|peak|most productive)",
        _I,
    ),
)
_P_LOW = (
    re.compile(
        r"\b(?:tired|low energy|sluggish|drained|slump|less focused|exhausted)\b"
        rf"{_SEP}\b(?P<part>morning|afternoon|evening)s?\b",
        _I,
    ),
    re.compile(
        r"\b(?P<part>morning|afternoon|evening)s?\s{1,3}(?:are|is)\s{1,3}(?:when\s{1,3}I'm\s{1,3})?"
        r"(?:slow|low energy|my slump|tiring)",
        _I,
    ),
)
_P_LIMIT = re.compile(
    rf"\b(?:never|no|not|nothing|don'?t|do not|won'?t)\b{_SEP}\b(?P<dir>before|after)\s{{1,3}}"
    r"(?P<tok>\d{1,2}(?::\d{2})?\s{0,2}(?:am|pm)?)\b",
    _I,
)
_P_BUFFER = (
    re.compile(r"\bbuffers?\s{1,3}(?:of\s{1,3})?(?P<tok>\d{1,3}\s{0,2}%)", _I),
    re.compile(r"(?P<tok>\d{1,3}\s{0,2}%)\s{1,3}(?:extra\s{1,3})?buffers?\b", _I),
    re.compile(r"\btakes?\s{1,3}(?P<tok>\d(?:\.\d{1,2})?\s{0,2}x)\b", _I),
)
_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_DAY_WORD = re.compile(rf"\b{_DAY}\b", _I)
_WEEKDAY_TITLE = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_HIGH_WORDS = re.compile(r"\b(?:deep work|focus|writing|study|studying|coding|thinking|creative)\b", _I)
_LOW_WORDS = re.compile(r"\b(?:emails?|admin|inbox|chores|errands)\b", _I)
_WORK_WORDS = re.compile(r"\b(?:work|working|office|hours)\b", _I)


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    """`availability_change` or `preference`."""
    payload: dict[str, Any]
    quote: str
    span: tuple[int, int]
    """Offsets of `quote` in the text that was searched."""


# --------------------------------------------------------------------------- small parsers


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _split_time(token: str) -> tuple[int, int] | None:
    hour, _, minute = token.partition(":")
    if not hour.isdigit() or (minute and not minute.isdigit()):
        return None
    return int(hour), int(minute or 0)


def _with_meridiem(hour: int, minute: int, mer: str) -> int | None:
    if not 1 <= hour <= 12 or minute > 59:
        return None
    base = 0 if hour == 12 else hour
    return (base + (12 if mer.lower() == "pm" else 0)) * 60 + minute


def _clock_range(s: str, sm: str | None, e: str, em: str | None) -> tuple[str, str] | None:
    a, b = _split_time(s), _split_time(e)
    if a is None or b is None or a[1] > 59 or b[1] > 59:
        return None
    if sm or em:
        start = _with_meridiem(*a, sm or em or "am")
        end = _with_meridiem(*b, em or sm or "am")
    elif a[0] > 12 or b[0] > 12:
        start = a[0] * 60 + a[1] if a[0] <= 23 else None
        end = b[0] * 60 + b[1] if b[0] <= 23 else None
    elif a[0] < 7:
        return None  # 1-2, 3-4: morning or afternoon? It is not guessed.
    else:
        start = a[0] * 60 + a[1]
        end = (b[0] + (12 if b[0] <= a[0] else 0)) * 60 + b[1]
    if start is None or end is None or end <= start or end > 23 * 60 + 59:
        return None
    return _hhmm(start), _hhmm(end)


def _limit_value(direction: str, token: str) -> str | None:
    """`before 10` -> 10:00; `after 6` -> 18:00; a clock hour with no am/pm is only read the usual way."""
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s{0,2}(am|pm)?", token.strip(), _I)
    if match is None:
        return None
    hour, minute, mer = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if minute > 59:
        return None
    if mer:
        total = _with_meridiem(hour, minute, mer)
    elif hour > 12:
        total = hour * 60 + minute if hour <= 23 else None
    elif direction == "before":
        total = hour * 60 + minute if 5 <= hour <= 12 else None
    else:
        total = (hour + 12) * 60 + minute if 1 <= hour <= 11 else (12 * 60 + minute if hour == 12 else None)
    return None if total is None or total == 0 else _hhmm(total)


def _buffer_value(token: str) -> float | None:
    text = token.strip().lower().replace(" ", "")
    try:
        if text.endswith("%"):
            value = 1 + int(text[:-1]) / 100
        elif text.endswith("x"):
            value = float(text[:-1])
        else:
            return None
    except ValueError:
        return None
    value = round(value, 2)
    return value if 1.0 <= value <= 2.0 else None


def _weekdays(expr: str) -> list[int]:
    """Weekday numbers of `Mon/Wed/Fri`, `Mon-Fri`, `Monday to Wednesday`, `Tue and Thu` (ranges may wrap)."""
    tokens = [(m.start(), m.end(), _DAY_NAMES[m.group(0)[:3].lower()]) for m in _DAY_WORD.finditer(expr)]
    days: list[int] = []
    for i, (_, end, day) in enumerate(tokens):
        if day not in days:
            days.append(day)
        if i + 1 < len(tokens):
            between = expr[end : tokens[i + 1][0]].strip().lower()
            if between in ("-", "\u2013", "to"):
                step = day
                while step != tokens[i + 1][2]:
                    step = (step + 1) % 7
                    if step not in days:
                        days.append(step)
    return days


def _part_times(part: str, part_of_day: Mapping[str, str]) -> tuple[str, str]:
    key = part.lower().rstrip("s")
    order = {
        "morning": ("morning", "afternoon"),
        "afternoon": ("afternoon", "evening"),
        "evening": ("evening", "night"),
    }
    a, b = order[key]
    return part_of_day.get(a) or DEFAULT_PART_OF_DAY[a], part_of_day.get(b) or DEFAULT_PART_OF_DAY[b]


def _role(label: str) -> str:
    if _HIGH_WORDS.search(label):
        return "energy_high"
    if _LOW_WORDS.search(label):
        return "energy_low"
    if _WORK_WORDS.search(label):
        return "work_window"
    return "protected"


_LABEL_TAIL = frozenset({"on", "every", "each", "at", "from", "and"})


def _short_label(label: str) -> str:
    words = injection.sanitise_label(label, max_len=80).split()[-3:]
    while words and words[-1].lower() in _LABEL_TAIL:  # "gym on Mondays" -> "gym"
        words.pop()
    return " ".join(words)[:40]


# --------------------------------------------------------------------------- candidates


_ROLE_TITLE = {
    "work_window": "Work hours",
    "energy_high": "Focus time",
    "energy_low": "Light work time",
    "no_meeting": "No meetings",
    "protected": "Protected time",
}
_ROLE_WHY = {
    "work_window": "Planning may use this time for work.",
    "energy_high": "Planning will use this time for demanding tasks first.",
    "energy_low": "Planning will use this time for light tasks first.",
    "no_meeting": "Planning will treat this as focus time.",
    "protected": "Planning will keep this time free of tasks.",
}


def _window(
    role: str, label: str, day: int, start: str, end: str, stated: list[str], derived: str | None, part: str | None
) -> dict[str, Any]:
    name = label.capitalize() if label and role in ("protected", "energy_high", "energy_low") else _ROLE_TITLE[role]
    when = "all day" if start == end == "00:00" else f"{start} to {end}"
    payload: dict[str, Any] = {
        "role": role,
        "kind": ROLE_KIND[role],
        "weekdays": [day],
        "start": start,
        "end": end,
        "label": label,
        "stated": stated,
        "title": f"{name}: {_WEEKDAY_TITLE[day]} {when}",
        "why": _ROLE_WHY[role],
    }
    if derived:
        payload["derived_from"] = derived
    if part:
        payload["part"] = part
    return payload


def _quote(text: str, match: re.Match[str]) -> tuple[str, tuple[int, int]]:
    raw = text[match.start() : match.end()]
    lead = len(raw) - len(raw.lstrip())
    start = match.start() + lead
    end = match.end() - (len(raw) - len(raw.rstrip()))
    return text[start:end], (start, end)


def _labelled_windows(text: str, clean: str, out: list[Candidate]) -> None:
    for pattern in (_P_DAYS_FIRST, _P_TIME_FIRST, _P_LABEL_AFTER):
        for m in pattern.finditer(clean):
            rng = _clock_range(m.group("s"), m.group("sm"), m.group("e"), m.group("em"))
            days = _weekdays(m.group("days"))
            label = _short_label(m.group("label"))
            if rng is None or not days or not label:
                continue
            quote, span = _quote(text, m)
            role = _role(label)
            range_text = clean[m.start("s") : m.end("em") if m.group("em") is not None else m.end("e")].strip()
            for day in days:
                payload = _window(role, label, day, rng[0], rng[1], [m.group("days"), range_text], None, None)
                out.append(Candidate("availability_change", payload, quote, span))


def _protected(text: str, clean: str, part_of_day: Mapping[str, str], out: list[Candidate]) -> None:
    for m in _P_PROTECT.finditer(clean):
        part = m.groupdict().get("part")
        whole = m.groupdict().get("whole")
        quote, span = _quote(text, m)
        for day in _weekdays(m.group("days")):
            if part:
                start, end = _part_times(part, part_of_day)
                payload = _window(
                    "protected", "", day, start, end, [m.group("days"), part], "part_of_day", part.lower().rstrip("s")
                )
            elif whole:
                payload = _window("protected", "", day, "00:00", "00:00", [m.group("days"), whole], "all_day", None)
            else:
                continue
            out.append(Candidate("availability_change", payload, quote, span))
    for m in _P_PROTECT_IS.finditer(clean):
        quote, span = _quote(text, m)
        for day in _weekdays(m.group("days")):
            payload = _window("protected", "", day, "00:00", "00:00", [m.group("days")], "all_day", None)
            out.append(Candidate("availability_change", payload, quote, span))


def _no_meetings(text: str, clean: str, part_of_day: Mapping[str, str], out: list[Candidate]) -> None:
    for m in _P_NO_MEETINGS.finditer(clean):
        part = m.groupdict().get("part")
        quote, span = _quote(text, m)
        for day in _weekdays(m.group("days")):
            if part:
                start, end = _part_times(part, part_of_day)
                payload = _window(
                    "no_meeting", "", day, start, end, [m.group("days"), part], "part_of_day", part.lower().rstrip("s")
                )
            else:
                payload = _window("no_meeting", "", day, "00:00", "00:00", [m.group("days")], "all_day", None)
            out.append(Candidate("availability_change", payload, quote, span))


def _energy(text: str, clean: str, part_of_day: Mapping[str, str], out: list[Candidate]) -> None:
    for role, patterns in (("energy_high", _P_HIGH), ("energy_low", _P_LOW)):
        for pattern in patterns:
            for m in pattern.finditer(clean):
                part = m.group("part")
                start, end = _part_times(part, part_of_day)
                quote, span = _quote(text, m)
                payload = _window(role, "", 0, start, end, [part], "part_of_day", part.lower().rstrip("s"))
                payload["weekdays"] = list(range(7))
                payload["title"] = f"{_ROLE_TITLE[role]}: every day {start} to {end}"
                out.append(Candidate("availability_change", payload, quote, span))


def _preferences(text: str, clean: str, out: list[Candidate]) -> None:
    for m in _P_LIMIT.finditer(clean):
        direction = m.group("dir").lower()
        value = _limit_value(direction, m.group("tok"))
        if value is None:
            continue
        key = f"no_tasks_{direction}"
        quote, span = _quote(text, m)
        payload: dict[str, Any] = {
            "key": key,
            "value": value,
            "stated": [m.group("tok").strip()],
            "title": f"No tasks {direction} {value}",
            "why": "Planning will not place tasks outside this limit.",
        }
        out.append(Candidate("preference", payload, quote, span))
    for pattern in _P_BUFFER:
        for m in pattern.finditer(clean):
            buffer = _buffer_value(m.group("tok"))
            if buffer is None:
                continue
            quote, span = _quote(text, m)
            payload = {
                "key": "buffer_default",
                "value": buffer,
                "stated": [m.group("tok").strip()],
                "title": f"Planning buffer {buffer:g}",
                "why": "Estimates will be multiplied by this when planning, so tasks get more room.",
            }
            out.append(Candidate("preference", payload, quote, span))


def dedupe_key(kind: str, payload: Mapping[str, Any]) -> str:
    """Identity of a candidate's effect (the label, quote and wording do not matter)."""
    if kind == "preference":
        return f"preference|{payload.get('key')}|{payload.get('value')}"
    days = ",".join(str(d) for d in payload.get("weekdays", []))
    return f"availability|{payload.get('kind')}|{days}|{payload.get('start')}|{payload.get('end')}"


def extract(text: str, *, part_of_day: Mapping[str, str] | None = None) -> list[Candidate]:
    """Candidates in text order, deduplicated by effect and capped at `MAX_CANDIDATES`."""
    prefs = part_of_day or DEFAULT_PART_OF_DAY
    clean = text.replace("<", " ").replace(">", " ")  # same length, so spans line up with `text`
    found: list[Candidate] = []
    _labelled_windows(text, clean, found)
    _protected(text, clean, prefs, found)
    _no_meetings(text, clean, prefs, found)
    _energy(text, clean, prefs, found)
    _preferences(text, clean, found)
    found.sort(
        key=lambda c: (c.span[0], c.kind, c.payload.get("weekdays", [0])[0] if c.kind == "availability_change" else 0)
    )
    seen: set[str] = set()
    out: list[Candidate] = []
    for cand in found:
        key = dedupe_key(cand.kind, cand.payload)
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
        if len(out) == MAX_CANDIDATES:
            break
    return out


# --------------------------------------------------------------------------- the trace guard


def _hour_stated(hour: int, minute: int, numbers: set[int]) -> bool:
    ok = hour in numbers or (hour >= 12 and hour - 12 in numbers) or (hour == 0 and 12 in numbers)
    return ok and (minute == 0 or minute in numbers)


def traces(payload: Mapping[str, Any], quote: str) -> bool:
    """True when every value in `payload` follows from tokens that really are in `quote`."""
    stated = payload.get("stated")
    if not isinstance(stated, list) or not stated or not all(isinstance(t, str) and t for t in stated):
        return False
    low = quote.lower()
    if not all(t.lower() in low for t in stated):
        return False
    if "key" in payload:
        return _preference_traces(payload, stated)
    return _window_traces(payload, quote)


def _preference_traces(payload: Mapping[str, Any], stated: list[str]) -> bool:
    key = payload.get("key")
    if key in ("no_tasks_before", "no_tasks_after"):
        return payload.get("value") == _limit_value(str(key).removeprefix("no_tasks_"), stated[0])
    if key == "buffer_default":
        value = _buffer_value(stated[0])
        return value is not None and payload.get("value") == value
    return False


def _window_traces(payload: Mapping[str, Any], quote: str) -> bool:
    role = payload.get("role")
    weekdays = payload.get("weekdays")
    if role not in ROLE_KIND or payload.get("kind") != ROLE_KIND[role]:
        return False
    if not isinstance(weekdays, list) or not weekdays or not all(isinstance(d, int) and 0 <= d <= 6 for d in weekdays):
        return False
    named = set(_weekdays(quote))
    if named:
        if not set(weekdays) <= named:
            return False
    elif weekdays != list(range(7)):
        return False
    start, end, derived = payload.get("start"), payload.get("end"), payload.get("derived_from")
    if derived is None:
        numbers = {int(n) for n in re.findall(r"\d+", quote)}
        for value in (start, end):
            parsed = _split_time(value) if isinstance(value, str) else None
            if parsed is None or not _hour_stated(parsed[0], parsed[1], numbers):
                return False
        return True
    if derived == "all_day":
        return start == end == "00:00"
    if derived == "part_of_day":
        part = payload.get("part")
        return part in PARTS and str(part) in quote.lower()
    return False
