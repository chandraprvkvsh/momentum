"""The pure balance core: logged facts in, plain counts against targets, a calm summary, protected-block
suggestions and (at most) one early-warning sentence out.

No database, clock, network or model is touched here. The clock reading is always a parameter. There is never a
numeric rating of the person: only counts against targets the owner set. Nothing is booked: a suggestion is data
that the web layer turns into an ordinary proposal after a confirm click. All fixed wording is linted at import
with the project's copy rules (no shame words, no scores, no streaks), and so is every sentence built here in tests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from momentum._core.timeutil.quiet import parse_hhmm
from momentum._core.timeutil.zones import local_to_utc, utc_to_local

from momentum.balance.model import (
    AREA_LABEL,
    AREAS,
    METRIC_BY_KEY,
    METRICS,
    SUGGESTABLE,
    Observation,
    Target,
)
from momentum.balance.week import Week
from momentum.daemon.copy import assert_clean_strict

__all__ = [
    "BUFFER_S",
    "DEADLINE_WITHIN_DAYS",
    "LATE_DAYS_LEFT",
    "MAX_PER_METRIC",
    "MAX_SUGGESTIONS",
    "MIN_SIGNALS",
    "EarlyWarning",
    "Row",
    "Suggestion",
    "build_rows",
    "early_warning",
    "late_work_line",
    "suggest_blocks",
    "weekly_summary",
]

LATE_DAYS_LEFT = 3
"""'Late in the week': this many days or fewer remain (Friday on)."""
DEADLINE_WITHIN_DAYS = 7
MIN_SIGNALS = 3
MIN_LOGGED_NIGHTS = 2
BUFFER_S = 600
"""Space kept around every busy block and every suggestion."""
ALIGN_S = 900
MAX_PER_METRIC = 2
MAX_SUGGESTIONS = 4
BLOCK_TITLES = {"deep_work": "Deep work", "exercise": "Exercise", "quality_time": "Time together", "rest": "Rest"}

TEXT = {
    "reached": "reached",
    "summary_tail": "These are counts against the targets you set, nothing more.",
    "warn_head": "Several things are stacking up this week: {facts}.",
    "warn_option": (
        "One small option: protect a single block for whichever matters most to you. "
        "Suggestions are on this page, and nothing is booked unless you confirm."
    ),
}
for _text in TEXT.values():
    assert_clean_strict(_text)
for _text in BLOCK_TITLES.values():
    assert_clean_strict(_text)

LATE_HOUR = 22
"""A work block that ends after this local hour counts for the optional late-night line."""


def late_work_line(count: int) -> str:
    """The one optional fact line (only shown when the owner turned it on): a count, no judgement."""
    noun = "work block ended" if count == 1 else "work blocks ended"
    line = f"{count} {noun} after {LATE_HOUR}:00 this week."
    assert_clean_strict(line)
    return line


_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class Row:
    metric: str
    area: str
    label: str
    target: int
    done: int | None
    """None = no source could answer (see `sentence`)."""
    planned: int
    logged: int
    days_left: int
    sentence: str
    note: str | None = None

    @property
    def available(self) -> bool:
        return self.done is not None

    @property
    def met(self) -> bool:
        return self.done is not None and self.done >= self.target

    @property
    def remaining(self) -> int:
        """Occurrences still wanted after what is done and what is already planned."""
        return 0 if self.done is None else max(self.target - self.done - self.planned, 0)


def _day_word(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _aggregate(metric: str, obs: Sequence[Observation]) -> tuple[int | None, int, int, str | None]:
    """(done, planned, logged nights, note) for one metric. Days are a set across sources; counts add."""
    mine = [o for o in obs if o.metric == metric]
    ok = [o for o in mine if o.available]
    bad = [o for o in mine if not o.available]
    reasons = [f"{o.source}: {o.reason or 'no reason given'}" for o in bad]
    if not ok:
        return None, 0, 0, "; ".join(reasons) or "no source reported this"
    days: set[str] = set()
    counts = 0
    for o in ok:
        days.update(o.days or ())
        counts += o.count or 0
    logged = len({d for o in ok for d in o.logged_days})
    note = (
        "partial: " + "; ".join(f"{o.source} unavailable: {o.reason or 'no reason given'}" for o in bad)
        if bad
        else None
    )
    return len(days) + counts, sum(o.planned for o in ok), logged, note


def _sentence(label: str, target: int, done: int | None, planned: int, days_left: int, reason: str | None) -> str:
    if done is None:
        return f"{label}: unavailable: {reason}"
    parts = [f"{label}: {done} of {target}"]
    if done >= target:
        parts.append(TEXT["reached"])
    elif planned:
        parts.append(f"{planned} more planned")
    parts.append(f"{_day_word(days_left)} left" if days_left else "week over")
    return ", ".join(parts)


def build_rows(
    targets: Mapping[str, Target], observations: Iterable[Observation], week: Week, today: date
) -> list[Row]:
    """One row per tracked metric (target above 0), in the fixed metric order."""
    obs = list(observations)
    left = week.days_left(today)
    rows: list[Row] = []
    for metric in METRICS:
        target = targets.get(metric.key)
        if target is None or target.target <= 0:
            continue
        done, planned, logged, note = _aggregate(metric.key, obs)
        reason = note if done is None else None
        note = None if done is None else note
        rows.append(
            Row(
                metric.key,
                metric.area,
                metric.label,
                target.target,
                done,
                planned,
                logged,
                left,
                _sentence(metric.label, target.target, done, planned, left, reason),
                note,
            )
        )
    return rows


def weekly_summary(rows: Sequence[Row], week: Week) -> str:
    """A calm paragraph of facts: counts per area, what is reached, what is open, what is unavailable."""
    parts = [f"Week of {week.start.isoformat()} to {week.end.isoformat()}."]
    for area in AREAS:
        bits = [f"{_lower_first(r.label)} {r.done} of {r.target}" for r in rows if r.area == area and r.available]
        if bits:
            parts.append(f"{AREA_LABEL[area]}: {', '.join(bits)}.")
    reached = [r.label for r in rows if r.met]
    still = [r.label for r in rows if r.available and not r.met]
    unavailable = [r.label for r in rows if not r.available]
    if reached:
        parts.append(f"Reached: {', '.join(reached)}.")
    if still:
        parts.append(f"Still open: {', '.join(still)}.")
    if unavailable:
        parts.append(f"Unavailable: {', '.join(unavailable)}.")
    parts.append(TEXT["summary_tail"])
    return " ".join(parts)


# --------------------------------------------------------------------------- early warning


@dataclass(frozen=True)
class EarlyWarning:
    text: str
    signals: tuple[str, ...]


def _deadline_phrase(days: int) -> str:
    if days <= 0:
        return "a deadline today"
    if days == 1:
        return "a deadline tomorrow"
    return f"a deadline in {days} days"


def early_warning(rows: Sequence[Row], *, deadline_days: Sequence[int], week: Week, today: date) -> EarlyWarning | None:
    """One sentence when at least three load signals stack up, else None. Facts and one small option, no diagnosis.

    Signals: exercise at 0 with nothing planned late in the week; relationship time at 0 with nothing planned;
    sleep nights at target at 0 after at least two logged nights, late in the week; a deadline within 7 days.
    A row no source could answer for never raises a signal.
    """
    by = {r.metric: r for r in rows}
    left = week.days_left(today)
    late = 1 <= left <= LATE_DAYS_LEFT
    found: list[tuple[str, str]] = []

    def empty(row: Row | None) -> bool:
        return row is not None and row.done == 0 and row.planned == 0

    ex, rel, sl = by.get("exercise"), by.get("quality_time"), by.get("sleep")
    if late and ex is not None and empty(ex):
        found.append(("exercise", f"{_lower_first(ex.label)} 0 of {ex.target}"))
    if rel is not None and empty(rel):
        found.append(("relationship", f"{_lower_first(rel.label)} 0 of {rel.target}"))
    if late and sl is not None and sl.done == 0 and sl.logged >= MIN_LOGGED_NIGHTS:
        found.append(("sleep", f"{_lower_first(sl.label)} 0 of {sl.target}"))
    soon = [d for d in deadline_days if 0 <= d <= DEADLINE_WITHIN_DAYS]
    if soon:
        found.append(("deadline", _deadline_phrase(min(soon))))
    if len(found) < MIN_SIGNALS:
        return None
    phrases = [p for _k, p in found]
    facts = ", ".join(phrases[:-1]) + f" and {phrases[-1]}"
    text = f"{TEXT['warn_head'].format(facts=facts)} {TEXT['warn_option']}"
    return EarlyWarning(text, tuple(k for k, _p in found))


# --------------------------------------------------------------------------- protected-block suggestions


@dataclass(frozen=True)
class Suggestion:
    metric: str
    area: str
    title: str
    start_utc: int
    end_utc: int
    tz: str
    start_local: str
    end_local: str
    sentence: str

    @property
    def key(self) -> str:
        return f"{self.metric}:{self.start_utc}:{self.end_utc}"


Interval = tuple[int, int]


def _merge(spans: Iterable[Interval]) -> list[Interval]:
    out: list[Interval] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _gaps(window: Interval, cuts: list[Interval]) -> list[Interval]:
    gaps: list[Interval] = []
    cursor = window[0]
    for start, end in cuts:
        if end <= cursor:
            continue
        if start >= window[1]:
            break
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < window[1]:
        gaps.append((cursor, window[1]))
    return gaps


def _wall(day: date, hhmm: str, tz: str) -> int:
    return int(local_to_utc(datetime.combine(day, parse_hhmm(hhmm)), tz).utc.timestamp())


def _quiet_cuts(day: date, quiet: tuple[str, str] | None, tz: str) -> list[Interval]:
    if quiet is None or quiet[0] == quiet[1]:
        return []
    midnight = _wall(day, "00:00", tz)
    next_midnight = int(local_to_utc(datetime.combine(day + timedelta(days=1), time()), tz).utc.timestamp())
    start, end = _wall(day, quiet[0], tz), _wall(day, quiet[1], tz)
    if quiet[0] > quiet[1]:  # wraps midnight: the early hours and the late evening of this date
        return [(midnight, end), (start, next_midnight)]
    return [(start, end)]


def _align_up(seconds: int) -> int:
    return -(-seconds // ALIGN_S) * ALIGN_S


def _local_stamp(utc_s: int, tz: str) -> str:
    return utc_to_local(datetime.fromtimestamp(utc_s, UTC), tz).strftime("%Y-%m-%dT%H:%M")


def _label_slot(start_local: str, end_local: str) -> str:
    day = date.fromisoformat(start_local[:10])
    return f"{_DAYS[day.weekday()]} {day.day} {_MONTHS[day.month - 1]}, {start_local[11:16]} to {end_local[11:16]}"


def suggest_blocks(
    rows: Sequence[Row],
    targets: Mapping[str, Target],
    week: Week,
    now: datetime,
    tz: str,
    busy: Iterable[Interval],
    quiet: tuple[str, str] | None,
) -> list[Suggestion]:
    """Free slots, inside the owner's windows and weekdays, for areas that still need time this week.

    Pure proposals: the earliest fitting slot on up to two different days per metric, at most four in all, never in
    the past, never over a busy block (10 minutes kept clear), never in quiet hours, never in another suggestion.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    now_s = int(now.timestamp())
    week_end = int(week.end_utc.timestamp())
    taken = _merge((s - BUFFER_S, e + BUFFER_S) for s, e in busy)
    by = {r.metric: r for r in rows}
    today = utc_to_local(now, tz).date()
    out: list[Suggestion] = []
    for metric in SUGGESTABLE:
        row, target = by.get(metric), targets.get(metric)
        if row is None or target is None or not row.available or row.remaining <= 0:
            continue
        need = min(row.remaining, MAX_PER_METRIC)
        picked = 0
        day = max(today, week.start)
        while day <= week.end and picked < need and len(out) < MAX_SUGGESTIONS:
            if day.weekday() in target.weekdays:
                lo = max(_wall(day, target.window_start, tz), _align_up(now_s))
                hi = min(_wall(day, target.window_end, tz), week_end)
                cuts = _merge([*taken, *_quiet_cuts(day, quiet, tz)])
                for g_start, g_end in _gaps((lo, hi), cuts) if lo < hi else []:
                    start = _align_up(g_start)
                    end = start + target.block_min * 60
                    if end <= g_end:
                        start_l, end_l = _local_stamp(start, tz), _local_stamp(end, tz)
                        title = BLOCK_TITLES[metric]
                        sentence = (
                            f"{_label_slot(start_l, end_l)}: {title} "
                            f"({_lower_first(row.label)} {row.done} of {row.target})"
                        )
                        out.append(
                            Suggestion(
                                metric, METRIC_BY_KEY[metric].area, title, start, end, tz, start_l, end_l, sentence
                            )
                        )
                        taken = _merge([*taken, (start - BUFFER_S, end + BUFFER_S)])
                        picked += 1
                        break
            day += timedelta(days=1)
    return out
