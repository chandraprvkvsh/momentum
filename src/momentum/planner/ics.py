"""A small, defensive, READ-ONLY iCalendar (.ics) reader (ADDENDUM-3 D9, phase P13).

Pure: text in, events and skip reasons out. It reads no clock (the caller passes `now` and the planning zone),
opens nothing, and keeps nothing except one short label per event. SUMMARY becomes a label; DESCRIPTION, LOCATION,
ATTENDEE, ORGANIZER, URL, ATTACH and every other property are dropped unread. Nothing in the file is ever fetched
or followed.

It understands: DTSTART/DTEND/DURATION (UTC, TZID, floating, all-day), RRULE (daily, weekly, monthly, yearly),
EXDATE, RECURRENCE-ID overrides, STATUS:CANCELLED, TRANSP:TRANSPARENT, and VTIMEZONE (an IANA name, a path-style
name, X-LIC-LOCATION, the file's own rules, or a few Windows names). A zone it cannot resolve skips the event; it
is never guessed.

Hostile input is bounded: the file size, the line count and length, the nesting depth, the number of events, the
repeat rule (sub-daily rules refused, a raw iteration budget, a per-event and a per-file cap on blocks), the date
range, and the length of an event. A file over a cap is refused whole (`IcsError`); one bad event is skipped with a
reason and the rest are kept.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from typing import Any

from dateutil import rrule as du
from dateutil import tz as du_tz

from momentum.llm import injection
from momentum.timeutil.zones import InvalidZoneError, local_to_utc, utc_to_local, validate_zone

__all__ = [
    "DEFAULT_TITLE",
    "MAX_BYTES",
    "MAX_DEPTH",
    "MAX_EVENTS",
    "MAX_OCCURRENCES",
    "MAX_TITLE",
    "WINDOW_DAYS",
    "IcsError",
    "IcsEvent",
    "Parsed",
    "Skipped",
    "parse",
    "parse_bytes",
]

MAX_BYTES = 1_048_576
MAX_LINES = 20_000
MAX_LINE = 4_096
MAX_EVENTS = 1_000
MAX_DEPTH = 6
MAX_OCCURRENCES = 400
MAX_PER_EVENT = 120
MAX_RAW_ITER = 50_000
MAX_DURATION_DAYS = 31
WINDOW_DAYS = 56
MAX_TITLE = 80
DEFAULT_TITLE = "Imported event"
_MIN_YEAR, _MAX_YEAR = 1970, 2100
_FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
_RULE_KEYS = frozenset(
    {
        "FREQ",
        "INTERVAL",
        "BYDAY",
        "BYMONTHDAY",
        "BYMONTH",
        "BYSETPOS",
        "BYWEEKNO",
        "BYYEARDAY",
        "BYHOUR",
        "BYMINUTE",
        "BYSECOND",
        "WKST",
    }
)
_WINDOWS_ZONES = {
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Central European Standard Time": "Europe/Warsaw",
    "Romance Standard Time": "Europe/Paris",
    "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kiev",
    "GTB Standard Time": "Europe/Bucharest",
    "Russian Standard Time": "Europe/Moscow",
    "Turkey Standard Time": "Europe/Istanbul",
    "India Standard Time": "Asia/Kolkata",
    "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC": "UTC",
}
_PATH_ZONE = re.compile(r"([A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){1,2})$")
_DATE = re.compile(r"(\d{4})(\d{2})(\d{2})$")
_DATETIME = re.compile(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)$")
_DURATION = re.compile(r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


class IcsError(ValueError):
    """The whole file is refused. The message is safe to show."""


@dataclass(frozen=True, slots=True)
class IcsEvent:
    uid: str
    occ_key: str
    """`once` for a single event, otherwise the nominal local start of this occurrence (the identity for re-imports)."""
    title: str
    start_utc: datetime
    end_utc: datetime
    all_day: bool
    floating: bool
    cancelled: bool
    flags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Skipped:
    label: str
    reason: str
    """free, no_end, bad_range, bad_date, unknown_zone, bad_rule, too_many, too_long, out_of_range, duplicate, no_uid,
    over_cap, over_cap_events"""


@dataclass(slots=True)
class Parsed:
    events: list[IcsEvent] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    seen_keys: set[tuple[str, str]] = field(default_factory=set)
    """(uid, occ_key) of every block in the window, including those left out of `events` by MAX_OCCURRENCES."""
    late_cancelled: list[IcsEvent] = field(default_factory=list)
    """Cancelled blocks past MAX_OCCURRENCES: a block imported earlier must still be offered for cancelling."""


class _Skip(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- reading lines


@dataclass(frozen=True, slots=True)
class _Prop:
    name: str
    params: dict[str, str]
    value: str


def _split_unquoted(text: str, sep: str, limit: int = -1) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    quoted = False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted and (limit < 0 or len(parts) < limit):
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    parts.append("".join(cur))
    return parts


def _parse_prop(line: str) -> _Prop | None:
    head_and_value = _split_unquoted(line, ":", 1)
    if len(head_and_value) != 2:
        return None
    pieces = _split_unquoted(head_and_value[0], ";")
    name = pieces[0].strip().upper()
    if not name:
        return None
    params: dict[str, str] = {}
    for piece in pieces[1:]:
        key, _, val = piece.partition("=")
        if key:
            params[key.strip().upper()] = val.strip().strip('"')
    return _Prop(name, params, head_and_value[1])


def _logical_lines(text: str) -> list[str]:
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(raw) > MAX_LINES:
        raise IcsError("This file has too many lines to import.")
    out: list[str] = []
    overflow = False
    for line in raw:
        if line[:1] in (" ", "\t") and out:
            if overflow or len(out[-1]) + len(line) - 1 > MAX_LINE:
                overflow = True
                out[-1] = ""  # a line over the cap is dropped whole, however it was folded
            else:
                out[-1] += line[1:]
            continue
        overflow = False
        out.append(line if len(line) <= MAX_LINE else "")
    return [line for line in out if line.strip()]


def _unescape(value: str) -> str:
    out: list[str] = []
    it = iter(range(len(value)))
    for i in it:
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append(" " if nxt in "nN" else nxt)
            next(it, None)
        else:
            out.append(ch)
    return "".join(out)


def _label(summary: str | None) -> tuple[str, tuple[str, ...]]:
    if not summary:
        return DEFAULT_TITLE, ()
    text = _unescape(summary)
    if injection.scan_markers(text):
        return DEFAULT_TITLE, ("instruction_like",)
    return injection.sanitise_label(text, max_len=MAX_TITLE) or DEFAULT_TITLE, ()


# --------------------------------------------------------------------------- zones


class _Zone:
    """Turns a naive wall time in one zone into UTC (gaps shift forward, repeated times use the first)."""

    def __init__(self, iana: str | None = None, ical: Any = None, utc: bool = False) -> None:
        self.iana, self.ical, self.utc = iana, ical, utc

    def to_utc(self, naive: datetime) -> datetime:
        if self.utc:
            return naive.replace(tzinfo=UTC)
        if self.iana is not None:
            return local_to_utc(naive, self.iana).utc.astimezone(UTC)
        stamped = naive.replace(tzinfo=self.ical)
        if not du_tz.datetime_exists(stamped):
            stamped = du_tz.resolve_imaginary(stamped)
        return stamped.astimezone(UTC)

    def from_utc(self, moment: datetime) -> datetime:
        if self.utc:
            return moment.astimezone(UTC).replace(tzinfo=None)
        if self.iana is not None:
            return utc_to_local(moment, self.iana)
        return moment.astimezone(self.ical).replace(tzinfo=None)


class _Zones:
    def __init__(self, planning_tz: str, vtimezones: list[list[str]]) -> None:
        self.planning = _Zone(iana=planning_tz)
        self.utc = _Zone(utc=True)
        self._blocks = vtimezones
        self._cache: dict[str, _Zone | None] = {}
        self._ical: Any = None

    def _ical_zones(self) -> Any:
        if self._ical is None:
            self._ical = False
            if self._blocks:
                body = "BEGIN:VCALENDAR\n" + "\n".join("\n".join(b) for b in self._blocks) + "\nEND:VCALENDAR\n"
                try:
                    self._ical = du_tz.tzical(StringIO(body))
                except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                    self._ical = False
        return self._ical

    def _location(self, tzid: str) -> str | None:
        for block in self._blocks:
            if any(ln.upper().startswith("TZID:") and ln[5:].strip() == tzid for ln in block):
                for ln in block:
                    if ln.upper().startswith("X-LIC-LOCATION:"):
                        return ln.split(":", 1)[1].strip()
        return None

    def get(self, tzid: str) -> _Zone | None:
        if tzid not in self._cache:
            self._cache[tzid] = self._resolve(tzid)
        return self._cache[tzid]

    def _resolve(self, tzid: str) -> _Zone | None:
        if len(tzid) > 128:
            return None
        candidates = [tzid]
        match = _PATH_ZONE.search(tzid)
        if match:
            parts = match.group(1).split("/")
            candidates += ["/".join(parts[i:]) for i in range(len(parts) - 1)]
        loc = self._location(tzid)
        if loc:
            candidates.append(loc)
        for name in candidates:
            try:
                validate_zone(name)
            except InvalidZoneError:
                continue
            return _Zone(iana=name)
        ical = self._ical_zones()
        if ical:
            found = ical.get(tzid)
            if found is not None:
                return _Zone(ical=found)
        mapped = _WINDOWS_ZONES.get(tzid)
        return _Zone(iana=mapped) if mapped else None


# --------------------------------------------------------------------------- values


@dataclass(frozen=True, slots=True)
class _When:
    kind: str
    """date | floating | zoned | utc"""
    naive: datetime
    zone: _Zone | None


def _check_year(year: int) -> None:
    if not _MIN_YEAR <= year <= _MAX_YEAR:
        raise _Skip("out_of_range")


def _parse_when(prop: _Prop, zones: _Zones, value: str | None = None) -> _When:
    text = (prop.value if value is None else value).strip()
    is_date = prop.params.get("VALUE", "").upper() == "DATE" or _DATE.match(text) is not None
    try:
        if is_date:
            m = _DATE.match(text)
            if m is None:
                raise _Skip("bad_date")
            _check_year(int(m.group(1)))
            return _When("date", datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))), None)
        m2 = _DATETIME.match(text)
        if m2 is None:
            raise _Skip("bad_date")
        _check_year(int(m2.group(1)))
        y, mo, d, h, mi, sec = (int(g) for g in m2.groups()[:6])
        naive = datetime(y, mo, d, h, mi, sec)
    except ValueError:
        raise _Skip("bad_date") from None
    if m2.group(7):
        return _When("utc", naive, zones.utc)
    tzid = prop.params.get("TZID")
    if tzid:
        zone = zones.get(tzid)
        if zone is None:
            raise _Skip("unknown_zone")
        return _When("zoned", naive, zone)
    return _When("floating", naive, zones.planning)


def _resolve(when: _When, zones: _Zones) -> datetime:
    if when.kind in ("date", "floating"):
        return zones.planning.to_utc(when.naive)
    assert when.zone is not None  # noqa: S101
    return when.zone.to_utc(when.naive)


def _parse_duration(text: str) -> timedelta | None:
    m = _DURATION.match(text.strip())
    if m is None or not any(m.groups()[1:]):
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups()[1:])
    delta = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -delta if m.group(1) == "-" else delta


# --------------------------------------------------------------------------- one event


@dataclass(slots=True)
class _Raw:
    props: dict[str, list[_Prop]]


def _first(raw: _Raw, name: str) -> _Prop | None:
    found = raw.props.get(name)
    return found[0] if found else None


def _format_key(naive: datetime, all_day: bool) -> str:
    return naive.date().isoformat() if all_day else naive.strftime("%Y-%m-%dT%H:%M")


@dataclass(slots=True)
class _Occ:
    key: str
    nominal: datetime
    start: datetime
    end: datetime


def _until_text(rule_until: str | None, when: _When, zones: _Zones, window_end: datetime) -> datetime:
    """The last naive start worth looking at: the window end plus two days, or the rule's own UNTIL if earlier."""
    zone = when.zone or zones.planning
    bound = zone.from_utc(window_end) + timedelta(days=2)
    if rule_until:
        m = _DATETIME.match(rule_until.strip())
        d = _DATE.match(rule_until.strip())
        try:
            if m:
                yy, mm, dd, hh, mn, ss = (int(g) for g in m.groups()[:6])
                value = datetime(yy, mm, dd, hh, mn, ss)
                if m.group(7):
                    value = zone.from_utc(value.replace(tzinfo=UTC))
                bound = min(bound, value)
            elif d:
                bound = min(bound, datetime(int(d.group(1)), int(d.group(2)), int(d.group(3)), 23, 59, 59))
        except (ValueError, OverflowError):
            raise _Skip("bad_rule") from None
    return bound


def _expand(
    raw: _Raw, start: _When, zones: _Zones, duration: timedelta | None, days: int, window: tuple[datetime, datetime]
) -> list[_Occ]:
    """Occurrences (inside the window) of one event; raises _Skip for a rule that is refused."""
    all_day = start.kind == "date"
    rrule_prop = _first(raw, "RRULE")

    def build(nominal: datetime) -> _Occ:
        st = _resolve(_When(start.kind, nominal, start.zone), zones)
        if all_day:
            en = zones.planning.to_utc(nominal + timedelta(days=days))
        else:
            assert duration is not None  # noqa: S101
            en = st + duration
        return _Occ(_format_key(nominal, all_day), nominal, st, en)

    def inside(occ: _Occ) -> bool:
        return occ.end > window[0] and occ.start < window[1]

    if rrule_prop is None:
        occ = build(start.naive)
        occ.key = "once"
        return [occ] if inside(occ) else []
    parts: dict[str, str] = {}
    for chunk in rrule_prop.value.split(";"):
        key, _, val = chunk.partition("=")
        if not key or not val or key.upper() in parts:
            raise _Skip("bad_rule")
        parts[key.upper()] = val
    count_text, until_text = parts.pop("COUNT", None), parts.pop("UNTIL", None)
    if parts.get("FREQ", "").upper() not in _FREQS or not set(parts) <= _RULE_KEYS:
        raise _Skip("bad_rule")
    try:
        count = int(count_text) if count_text is not None else None
        if count is not None and count < 1:
            raise ValueError
        if "INTERVAL" in parts and not 1 <= int(parts["INTERVAL"]) <= 1000:
            raise ValueError
    except ValueError:
        raise _Skip("bad_rule") from None
    bound = _until_text(until_text, start, zones, window[1])
    text = ";".join(f"{k}={v}" for k, v in parts.items()) + ";UNTIL=" + bound.strftime("%Y%m%dT%H%M%S")
    try:
        rule = du.rrulestr(text, dtstart=start.naive)
    except (ValueError, TypeError, KeyError, IndexError):
        raise _Skip("bad_rule") from None
    _require_possible(parts, start.naive)
    found: list[_Occ] = []
    seen = 0
    try:
        for seen, nominal in enumerate(rule, start=1):
            if (count is not None and seen > count) or seen > MAX_RAW_ITER:
                break
            if nominal > bound:
                break
            occ = build(nominal)
            if occ.start >= window[1]:
                break
            if inside(occ):
                found.append(occ)
                if len(found) > MAX_PER_EVENT:
                    raise _Skip("too_many")
    except (ValueError, OverflowError):
        raise _Skip("bad_rule") from None
    if seen > MAX_RAW_ITER:
        raise _Skip("too_many")
    return found


def _require_possible(parts: dict[str, str], dtstart: datetime) -> None:
    """Refuse a rule that can never match (for example 30 February) before it can make the iterator spin.

    dateutil only checks UNTIL when it has a hit, so a rule with no hits would walk to the year 9999 day by day.
    The same BY-parts as a YEARLY rule reach that verdict in a few thousand cheap steps.
    """
    probe = {k: v for k, v in parts.items() if k not in ("FREQ", "INTERVAL", "BYSETPOS")}
    text = ";".join(["FREQ=YEARLY", *(f"{k}={v}" for k, v in probe.items())])
    try:
        if next(iter(du.rrulestr(text, dtstart=dtstart)), None) is None:
            raise _Skip("bad_rule")
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        raise _Skip("bad_rule") from None


def _exdates(raw: _Raw, zones: _Zones) -> tuple[set[datetime], set[date]]:
    instants: set[datetime] = set()
    days: set[date] = set()
    for prop in raw.props.get("EXDATE", []):
        for piece in prop.value.split(","):
            try:
                when = _parse_when(prop, zones, piece)
            except _Skip:
                continue
            if when.kind == "date":
                days.add(when.naive.date())
            else:
                instants.add(_resolve(when, zones))
    return instants, days


# --------------------------------------------------------------------------- the file


def parse_bytes(raw: bytes, *, now: datetime, tz: str, window_days: int = WINDOW_DAYS) -> Parsed:
    """Like `parse`, for the uploaded bytes (size and encoding are checked here, before anything is parsed)."""
    if len(raw) > MAX_BYTES:
        raise IcsError("This file is too large to import (the limit is 1 MiB).")
    if b"\x00" in raw:
        raise IcsError("This is not an iCalendar file.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise IcsError("This is not an iCalendar file (it is not UTF-8 text).") from None
    return parse(text, now=now, tz=tz, window_days=window_days)


def _components(lines: list[str]) -> tuple[list[_Raw], list[list[str]], int]:
    """(events, time zone blocks, events beyond MAX_EVENTS that were left out)."""
    if not lines or lines[0].strip().upper() != "BEGIN:VCALENDAR":
        raise IcsError("This is not an iCalendar file.")
    stack: list[str] = []
    events: list[_Raw] = []
    zones: list[list[str]] = []
    current: _Raw | None = None
    tzblock: list[str] | None = None
    dropped = 0
    for line in lines:
        prop = _parse_prop(line)
        if prop is None:
            continue
        if prop.name == "BEGIN":
            stack.append(prop.value.strip().upper())
            if len(stack) > MAX_DEPTH:
                raise IcsError("This file is nested too deeply to import.")
            if stack == ["VCALENDAR", "VEVENT"]:
                if len(events) >= MAX_EVENTS:
                    dropped += 1  # counted and reported, never silently lost; the first MAX_EVENTS are kept
                else:
                    current = _Raw({})
                    events.append(current)
            elif stack == ["VCALENDAR", "VTIMEZONE"]:
                tzblock = []
            if tzblock is not None:
                tzblock.append(line)
            continue
        if prop.name == "END":
            if tzblock is not None:
                tzblock.append(line)
            if stack and stack[-1] == "VTIMEZONE" and len(stack) == 2 and tzblock is not None:
                zones.append(tzblock)
                tzblock = None
            if stack == ["VCALENDAR", "VEVENT"]:
                current = None
            if stack:
                stack.pop()
            continue
        if tzblock is not None:
            tzblock.append(line)
        if current is not None and stack == ["VCALENDAR", "VEVENT"]:
            current.props.setdefault(prop.name, []).append(prop)
    return events, zones, dropped


def parse(text: str, *, now: datetime, tz: str, window_days: int = WINDOW_DAYS) -> Parsed:
    """Events whose time overlaps `[today 00:00 in tz, + window_days)`. Raises IcsError for a refused file."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("parse needs an aware `now`")
    lines = _logical_lines(text)
    raws, vtz, dropped_events = _components(lines)
    zones = _Zones(tz, vtz)
    today = utc_to_local(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = local_to_utc(today, tz).utc.astimezone(UTC)
    window = (window_start, window_start + timedelta(days=window_days))
    out = Parsed()
    seen_uids: set[str] = set()
    masters: dict[str, list[tuple[_Raw, str]]] = {}
    overrides: list[tuple[_Raw, str]] = []
    for raw in raws:
        summary = _first(raw, "SUMMARY")
        title, _ = _label(summary.value if summary else None)
        uid_prop = _first(raw, "UID")
        uid = uid_prop.value.strip() if uid_prop else ""
        if not uid or len(uid) > 1024:
            out.skipped.append(Skipped(title, "no_uid"))
            continue
        if _first(raw, "RECURRENCE-ID") is not None:
            overrides.append((raw, uid))
            continue
        if uid in seen_uids:
            out.skipped.append(Skipped(title, "duplicate"))
            continue
        seen_uids.add(uid)
        masters.setdefault(uid, []).append((raw, uid))
    events: list[IcsEvent] = []
    occ_index: dict[tuple[str, datetime], int] = {}
    for uid, group in masters.items():
        raw = group[0][0]
        try:
            built = _build_event(raw, uid, zones, window)
        except _Skip as skip:
            summary = _first(raw, "SUMMARY")
            out.skipped.append(Skipped(_label(summary.value if summary else None)[0], skip.reason))
            continue
        for ev in built:
            occ_index[(uid, ev.start_utc)] = len(events)
            events.append(ev)
    for raw, uid in overrides:
        _apply_override(raw, uid, zones, window, events, occ_index, out)
    events = _finish(events, out)
    out.seen_keys = {(e.uid, e.occ_key) for e in events}
    events.sort(key=lambda e: (e.start_utc, e.uid, e.occ_key))
    if len(events) > MAX_OCCURRENCES:
        late = events[MAX_OCCURRENCES:]
        events = events[:MAX_OCCURRENCES]  # the soonest ones are kept
        out.late_cancelled = [e for e in late if e.cancelled]
        left_out = len(late) - len(out.late_cancelled)
        if left_out:
            out.skipped.append(Skipped(f"{left_out} later blocks", "over_cap"))
            out.notes.append(
                f"Only the first {MAX_OCCURRENCES} blocks in the next {window_days // 7} weeks were read; "
                f"{left_out} later ones were left out. Import a shorter range or fewer repeating events to get "
                "the rest."
            )
    if dropped_events:
        out.skipped.append(Skipped(f"{dropped_events} events", "over_cap_events"))
        out.notes.append(
            f"Only the first {MAX_EVENTS} events in the file were read; {dropped_events} more were left out. "
            "Split the export into smaller files to import the rest."
        )
    out.events = events
    if any(p.name == "RDATE" for r in raws for p in r.props.get("RDATE", [])):
        out.notes.append("Extra dates added with RDATE are not imported.")
    return out


def _finish(events: list[IcsEvent], out: Parsed) -> list[IcsEvent]:
    kept: list[IcsEvent] = []
    seen: set[tuple[str, str]] = set()
    for ev in events:
        key = (ev.uid, ev.occ_key)
        if key in seen:
            out.skipped.append(Skipped(ev.title, "duplicate"))
            continue
        seen.add(key)
        kept.append(ev)
    return kept


def _event_times(raw: _Raw, zones: _Zones) -> tuple[_When, timedelta | None, int]:
    start_prop = _first(raw, "DTSTART")
    if start_prop is None:
        raise _Skip("bad_date")
    start = _parse_when(start_prop, zones)
    end_prop, dur_prop = _first(raw, "DTEND"), _first(raw, "DURATION")
    if start.kind == "date":
        if end_prop is not None:
            end = _parse_when(end_prop, zones)
            days = (end.naive.date() - start.naive.date()).days
        elif dur_prop is not None:
            delta = _parse_duration(dur_prop.value)
            if delta is None:
                raise _Skip("bad_range")
            days = max(delta.days, 1) if delta.days or delta.seconds else 0
        else:
            days = 1
        if days <= 0:
            raise _Skip("bad_range")
        if days > MAX_DURATION_DAYS:
            raise _Skip("too_long")
        return start, None, days
    if end_prop is not None:
        end = _parse_when(end_prop, zones)
        duration = _resolve(end, zones) - _resolve(start, zones)
    elif dur_prop is not None:
        parsed = _parse_duration(dur_prop.value)
        if parsed is None:
            raise _Skip("bad_range")
        duration = parsed
    else:
        raise _Skip("no_end")
    if duration <= timedelta(0):
        raise _Skip("bad_range")
    if duration > timedelta(days=MAX_DURATION_DAYS):
        raise _Skip("too_long")
    return start, duration, 0


def _build_event(raw: _Raw, uid: str, zones: _Zones, window: tuple[datetime, datetime]) -> list[IcsEvent]:
    summary = _first(raw, "SUMMARY")
    title, flags = _label(summary.value if summary else None)
    status = _first(raw, "STATUS")
    cancelled = status is not None and status.value.strip().upper() == "CANCELLED"
    transp = _first(raw, "TRANSP")
    if not cancelled and transp is not None and transp.value.strip().upper() == "TRANSPARENT":
        raise _Skip("free")
    start, duration, days = _event_times(raw, zones)
    occs = _expand(raw, start, zones, duration, days, window)
    ex_instants, ex_days = _exdates(raw, zones)
    events: list[IcsEvent] = []
    for occ in occs:
        if occ.start in ex_instants or occ.nominal.date() in ex_days:
            continue
        events.append(
            IcsEvent(
                uid=uid,
                occ_key=occ.key,
                title=title,
                start_utc=occ.start,
                end_utc=occ.end,
                all_day=start.kind == "date",
                floating=start.kind in ("date", "floating"),
                cancelled=cancelled,
                flags=flags,
            )
        )
    return events


def _apply_override(
    raw: _Raw,
    uid: str,
    zones: _Zones,
    window: tuple[datetime, datetime],
    events: list[IcsEvent],
    index: dict[tuple[str, datetime], int],
    out: Parsed,
) -> None:
    rid = _first(raw, "RECURRENCE-ID")
    assert rid is not None  # noqa: S101
    summary = _first(raw, "SUMMARY")
    title, flags = _label(summary.value if summary else None)
    status = _first(raw, "STATUS")
    cancelled = status is not None and status.value.strip().upper() == "CANCELLED"
    try:
        when = _parse_when(rid, zones)
        original = _resolve(when, zones)
    except _Skip as skip:
        out.skipped.append(Skipped(title, skip.reason))
        return
    at = index.get((uid, original))
    if cancelled:
        if at is not None:
            old = events[at]
            events[at] = IcsEvent(
                uid, old.occ_key, old.title, old.start_utc, old.end_utc, old.all_day, old.floating, True, old.flags
            )
        return
    try:
        start, duration, days = _event_times(raw, zones)
    except _Skip as skip:
        out.skipped.append(Skipped(title, skip.reason))
        return
    all_day = start.kind == "date"
    st = _resolve(start, zones)
    en = zones.planning.to_utc(start.naive + timedelta(days=days)) if all_day else st + (duration or timedelta(0))
    key = events[at].occ_key if at is not None else _format_key(when.naive, when.kind == "date")
    if not (en > window[0] and st < window[1]):
        if at is not None:
            old = events[at]
            events[at] = IcsEvent(
                uid, old.occ_key, old.title, old.start_utc, old.end_utc, old.all_day, old.floating, True, old.flags
            )
        return
    new = IcsEvent(uid, key, title, st, en, all_day, start.kind in ("date", "floating"), False, flags)
    if at is not None:
        events[at] = new
    else:
        events.append(new)
