"""Recurrence: RecurSpec <-> RRULE text, and expansion into zoned occurrences.

Rules are expanded with `dateutil.rrule` on NAIVE local datetimes; each occurrence is then
given its zone through `zones.local_to_utc` (gap times shift forward, ambiguous times use the
first occurrence). `occurrence_key` is the nominal local date, so an occurrence can never be
materialised twice for one local day. Monthly rules on the 29th-31st follow RFC 5545 (months
without that day are skipped) and produce a warning suggesting BYMONTHDAY=-1.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from dateutil import rrule as du

from momentum.interfaces import PartOfDay, Prefs
from momentum.timeutil.whenspec import DEFAULT_PART_OF_DAY
from momentum.timeutil.zones import InvalidZoneError, effective_zone, local_to_utc, utc_to_local, validate_zone

__all__ = [
    "Occurrence",
    "RecurSpec",
    "RecurSpecError",
    "RuleWarning",
    "dtstart_for",
    "effective_tz",
    "next_occurrence",
    "occurrences",
    "rrule_to_spec",
    "rule_warnings",
    "spec_to_rrule",
]

effective_tz = effective_zone
"""Zone a recurring item is expanded in: floating follows the current zone, fixed_zone is pinned."""

_FREQS = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY"}
_FREQ_BACK = {v: k for k, v in _FREQS.items()}
_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_UNTIL = re.compile(r"(\d{4})(\d{2})(\d{2})(?:T235959)?")
_MAX_INTERVAL = 366


class RecurSpecError(ValueError):
    """The recurrence spec or RRULE text is malformed or unsupported."""


@dataclass(frozen=True, slots=True)
class RecurSpec:
    """A recurrence extracted by the LLM (`PLAN` section 4.2)."""

    freq: str
    """daily | weekly | monthly"""
    interval: int = 1
    byweekday: tuple[str, ...] = ()
    """Two-letter RFC codes MO..SU."""
    bymonthday: int | None = None
    """1-31, or -1 for the last day of the month."""
    time: str | None = None
    part_of_day: PartOfDay | None = None
    until: str | None = None
    """Inclusive last date, ISO YYYY-MM-DD."""
    count: int | None = None
    tz: str | None = None
    """IANA zone; implies a fixed_zone recurrence."""


@dataclass(frozen=True, slots=True)
class RuleWarning:
    code: str
    message: str
    suggestion: str | None = None
    """A replacement RRULE text, when there is one."""


@dataclass(frozen=True, slots=True)
class Occurrence:
    nominal_local: datetime
    """The wall time the rule asked for (naive)."""
    local: datetime
    """The wall time actually used (naive); differs from nominal only in a DST gap."""
    tz: str
    utc: datetime
    occurrence_key: str
    """Nominal local date, YYYY-MM-DD; unique per reminder."""
    dst_adjusted: bool = False


def _check_time(text: str) -> None:
    if _HHMM.fullmatch(text) is None:
        raise RecurSpecError(f"time must be HH:MM, got {text!r}")


def _validate(spec: RecurSpec) -> None:
    if spec.freq not in _FREQS:
        raise RecurSpecError(f"freq must be one of {sorted(_FREQS)}, got {spec.freq!r}")
    if not 1 <= spec.interval <= _MAX_INTERVAL:
        raise RecurSpecError(f"interval out of range: {spec.interval}")
    for code in spec.byweekday:
        if code not in _DAYS:
            raise RecurSpecError(f"bad weekday code: {code!r}")
    if spec.bymonthday is not None:
        if not (1 <= spec.bymonthday <= 31 or spec.bymonthday == -1):
            raise RecurSpecError(f"bymonthday must be 1-31 or -1, got {spec.bymonthday}")
        if spec.freq != "monthly":
            raise RecurSpecError("bymonthday is only valid for monthly rules")
    if spec.byweekday and spec.freq == "monthly":
        raise RecurSpecError("byweekday is not supported for monthly rules")
    if spec.until is not None:
        try:
            date.fromisoformat(spec.until)
        except ValueError as exc:
            raise RecurSpecError(f"bad until date: {spec.until!r}") from exc
    if spec.count is not None and spec.count < 1:
        raise RecurSpecError("count must be at least 1")
    if spec.until is not None and spec.count is not None:
        raise RecurSpecError("use either until or count, not both")
    if spec.time is not None:
        _check_time(spec.time)
    if spec.tz is not None:
        try:
            validate_zone(spec.tz)
        except InvalidZoneError as exc:
            raise RecurSpecError(str(exc)) from exc


def spec_to_rrule(spec: RecurSpec) -> str:
    """RRULE text for a RecurSpec (no DTSTART; the time lives in `dtstart_local`)."""
    _validate(spec)
    parts = [f"FREQ={_FREQS[spec.freq]}"]
    if spec.interval != 1:
        parts.append(f"INTERVAL={spec.interval}")
    if spec.byweekday:
        parts.append("BYDAY=" + ",".join(spec.byweekday))
    if spec.bymonthday is not None:
        parts.append(f"BYMONTHDAY={spec.bymonthday}")
    if spec.until is not None:
        parts.append("UNTIL=" + spec.until.replace("-", "") + "T235959")
    if spec.count is not None:
        parts.append(f"COUNT={spec.count}")
    return ";".join(parts)


def _parse_parts(text: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for chunk in text.split(";"):
        key, sep, value = chunk.partition("=")
        if not sep or not key or not value or key in parts:
            raise RecurSpecError(f"bad RRULE segment: {chunk!r}")
        parts[key.upper()] = value
    return parts


def _to_int(name: str, value: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise RecurSpecError(f"{name} must be an integer, got {value!r}") from exc


def rrule_to_spec(text: str, dtstart_local: str | None = None, tz: str | None = None) -> RecurSpec:
    """Parse RRULE text (only the subset `spec_to_rrule` writes) back into a RecurSpec."""
    parts = _parse_parts(text)
    allowed = {"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "UNTIL", "COUNT"}
    unknown = set(parts) - allowed
    if unknown:
        raise RecurSpecError(f"unsupported RRULE parts: {sorted(unknown)}")
    if parts.get("FREQ") not in _FREQ_BACK:
        raise RecurSpecError(f"unsupported or missing FREQ: {parts.get('FREQ')!r}")
    until: str | None = None
    if "UNTIL" in parts:
        match = _UNTIL.fullmatch(parts["UNTIL"])
        if match is None:
            raise RecurSpecError(f"unsupported UNTIL: {parts['UNTIL']!r}")
        until = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    bymonthday = _to_int("BYMONTHDAY", parts["BYMONTHDAY"]) if "BYMONTHDAY" in parts else None
    spec = RecurSpec(
        freq=_FREQ_BACK[parts["FREQ"]],
        interval=_to_int("INTERVAL", parts["INTERVAL"]) if "INTERVAL" in parts else 1,
        byweekday=tuple(parts["BYDAY"].split(",")) if "BYDAY" in parts else (),
        bymonthday=bymonthday,
        time=dtstart_local.split("T", 1)[1] if dtstart_local and "T" in dtstart_local else None,
        until=until,
        count=_to_int("COUNT", parts["COUNT"]) if "COUNT" in parts else None,
        tz=tz,
    )
    _validate(spec)
    return spec


def rule_warnings(rrule_text: str) -> list[RuleWarning]:
    """Warnings to show at confirm time (day 29-31 monthly rules skip short months)."""
    parts = _parse_parts(rrule_text)
    warnings: list[RuleWarning] = []
    day = parts.get("BYMONTHDAY")
    if parts.get("FREQ") == "MONTHLY" and day is not None and day.isdigit() and 29 <= int(day) <= 31:
        suggestion = ";".join(
            "BYMONTHDAY=-1" if chunk.startswith("BYMONTHDAY=") else chunk for chunk in rrule_text.split(";")
        )
        warnings.append(
            RuleWarning(
                code="month_day_may_skip",
                message=f"Months without a day {day} will be skipped; 'last day of the month' avoids that.",
                suggestion=suggestion,
            )
        )
    return warnings


def dtstart_for(spec: RecurSpec, start_date: date, prefs: Prefs) -> str:
    """`dtstart_local` text (YYYY-MM-DDTHH:MM) for the spec's time of day on `start_date`."""
    if spec.time is not None:
        wall = spec.time
    elif spec.part_of_day is not None:
        wall = prefs.part_of_day_times.get(spec.part_of_day) or DEFAULT_PART_OF_DAY[spec.part_of_day]
    else:
        wall = prefs.default_time
    _check_time(wall)
    return f"{start_date.isoformat()}T{wall}"


def _parse_dtstart(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise RecurSpecError(f"bad dtstart_local: {text!r}") from exc
    if parsed.tzinfo is not None:
        raise RecurSpecError("dtstart_local must be a naive local time")
    return parsed.replace(second=0, microsecond=0)


def _build_rule(rrule_text: str, dtstart: datetime) -> du.rrule:
    try:
        rule = du.rrulestr(rrule_text, dtstart=dtstart)
    except (ValueError, TypeError) as exc:
        raise RecurSpecError(f"bad RRULE: {rrule_text!r}") from exc
    if not isinstance(rule, du.rrule):  # pragma: no cover - rrulestr returns rruleset only for multi-line input
        raise RecurSpecError("only a single RRULE is supported")
    return rule


def occurrences(
    rrule_text: str, dtstart_local: str, tz: str, after_utc: datetime | None = None
) -> Iterator[Occurrence]:
    """Zoned occurrences in order, strictly after `after_utc` when given. May be infinite."""
    start = _parse_dtstart(dtstart_local)
    validate_zone(tz)
    if after_utc is not None and (after_utc.tzinfo is None or after_utc.utcoffset() is None):
        raise RecurSpecError("after_utc must be timezone-aware")
    rule = _build_rule(rrule_text, start)
    # dateutil must walk from dtstart (interval and COUNT depend on it); start yielding a day or two
    # before `after_utc` in naive local time so DST and offset differences cannot hide a candidate.
    stream: Iterator[datetime] = iter(rule)
    if after_utc is not None:
        stream = rule.xafter(max(start, utc_to_local(after_utc, tz) - timedelta(days=2)), inc=True)
    for nominal in stream:
        resolved = local_to_utc(nominal, tz)
        if after_utc is not None and resolved.utc <= after_utc:
            continue
        yield Occurrence(
            nominal_local=nominal,
            local=resolved.local,
            tz=tz,
            utc=resolved.utc.astimezone(UTC),
            occurrence_key=nominal.date().isoformat(),
            dst_adjusted=resolved.dst_adjusted,
        )


def next_occurrence(rrule_text: str, dtstart_local: str, tz: str, after_utc: datetime) -> Occurrence | None:
    """The first occurrence strictly after `after_utc`, or None when the series has ended."""
    return next(occurrences(rrule_text, dtstart_local, tz, after_utc), None)
