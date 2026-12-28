"""Balance orchestration: gather facts from momentum's own data, the quick log and (only with consent) the two
read-only adapters, run the pure core, and turn a confirmed suggestion into an ordinary proposal.

Sources and their rules:
- planner (always): committed and done time blocks whose title matches an area's keywords; active top-priority
  tasks due within 7 days (deadline signal).
- quick log (always): entries the owner typed on the Balance page.
- work summary and vitalis: OFF until the owner switches each on; failures show as "unavailable: reason".
Nothing here writes outside the balance tables, except `confirm_suggestion`, which writes one `proposals` row that
only becomes a time block when the owner accepts it like any other proposal.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from momentum._core.timeutil.zones import utc_to_local

from momentum.balance import core, store
from momentum.balance.adapters.vitalis import VitalisFacts, read_vitalis
from momentum.balance.adapters.work import WorkFacts, read_work_summary
from momentum.balance.model import METRICS, Observation, Target
from momentum.balance.week import Week, week_of
from momentum.config import Settings
from momentum.db.connection import write_tx
from momentum.services import proposals

__all__ = ["BalanceView", "ConfirmRefused", "Readers", "confirm_suggestion", "gather", "to_json"]

DEADLINE_DAYS = core.DEADLINE_WITHIN_DAYS
WorkReader = Callable[[str, str, date, date], WorkFacts]
VitalisReader = Callable[[str, Week, int], VitalisFacts]


@dataclass
class Readers:
    """The two optional sources. Tests pass fakes; the defaults are the real read-only adapters."""

    work: WorkReader = field(
        default=lambda url, token, week_start, today: read_work_summary(url, token, week_start, today)
    )
    vitalis: VitalisReader = field(default=lambda path, week, minutes: read_vitalis(path, week, minutes))


@dataclass
class SourceLine:
    name: str
    enabled: bool
    status: str


@dataclass
class BalanceView:
    week: Week
    today: date
    targets: dict[str, Target]
    rows: list[core.Row]
    summary: str
    warning: core.EarlyWarning | None
    suggestions: list[core.Suggestion]
    deadline_days: tuple[int, ...]
    sources: list[SourceLine]
    consent: dict[str, bool]
    config: store.SourceConfig
    sleep_hours: float
    log: list[store.LogEntry]
    late_work: int | None = None
    """Work blocks that ended after 22:00 this week; None while the owner has not turned the line on."""


def _matcher(words: tuple[str, ...]) -> re.Pattern[str] | None:
    if not words:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)


def _local_blocks(
    db: sqlite3.Connection, targets: dict[str, Target], week: Week, now_s: int
) -> tuple[list[Observation], list[tuple[int, int]]]:
    """Time-block observations by keyword, plus the busy intervals (every committed block in the week)."""
    start_s, end_s = int(week.start_utc.timestamp()), int(week.end_utc.timestamp())
    matchers = {m.key: _matcher(targets[m.key].keywords) for m in METRICS if m.key in targets}
    done_days: dict[str, set[str]] = {m.key: set() for m in METRICS}
    done_count = {m.key: 0 for m in METRICS}
    planned = {m.key: 0 for m in METRICS}
    busy: list[tuple[int, int]] = []
    rows = db.execute(
        "SELECT title, start_local, start_utc, end_utc, kind, status FROM time_blocks "
        "WHERE status IN ('done','committed') AND end_utc>? AND start_utc<? LIMIT 5000",
        (start_s, end_s),
    ).fetchall()
    for r in rows:
        if r["status"] == "committed":
            busy.append((int(r["start_utc"]), int(r["end_utc"])))
        if r["kind"] in ("buffer", "break"):
            continue
        key = next((m.key for m in METRICS if (p := matchers.get(m.key)) and p.search(str(r["title"]))), None)
        if key is None:
            continue
        passed_event = r["kind"] == "fixed" and r["status"] == "committed" and int(r["end_utc"]) <= now_s
        if r["status"] == "done" or passed_event:
            done_count[key] += 1  # a calendar event or protected block counts once its time has passed
            done_days[key].add(str(r["start_local"])[:10])
        elif int(r["start_utc"]) >= now_s:
            planned[key] += 1
    obs: list[Observation] = []
    for m in METRICS:
        if m.key == "outreach" or m.key == "sleep":
            continue
        if m.counts_days:
            obs.append(Observation(m.key, "planner", days=tuple(sorted(done_days[m.key])), planned=planned[m.key]))
        else:
            obs.append(Observation(m.key, "planner", count=done_count[m.key], planned=planned[m.key]))
    return obs, busy


def _late_work(db: sqlite3.Connection, targets: dict[str, Target], week: Week, now_s: int, tz: str) -> int:
    """Work blocks (task blocks, and events titled with the deep-work keywords) that ended after 22:00 local time."""
    start_s, end_s = int(week.start_utc.timestamp()), int(week.end_utc.timestamp())
    matcher = _matcher(targets["deep_work"].keywords) if "deep_work" in targets else None
    count = 0
    rows = db.execute(
        "SELECT title, start_utc, end_utc, kind, status FROM time_blocks "
        "WHERE status IN ('done','committed') AND end_utc>? AND end_utc<=? AND end_utc<=? LIMIT 5000",
        (start_s, end_s, now_s),
    ).fetchall()
    for r in rows:
        if not (r["kind"] == "task" or (matcher is not None and matcher.search(str(r["title"])))):
            continue
        if r["kind"] in ("buffer", "break"):
            continue
        began = utc_to_local(datetime.fromtimestamp(int(r["start_utc"]), UTC), tz)
        ended = utc_to_local(datetime.fromtimestamp(int(r["end_utc"]), UTC), tz)
        if ended.replace(tzinfo=None) > datetime.combine(began.date(), time(core.LATE_HOUR, 0)):
            count += 1
    return count


def _open_proposal_spans(db: sqlite3.Connection) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for p in proposals.list_proposals(db, status="proposed", kind="time_block"):
        try:
            spans.append((int(p.payload["start_utc"]), int(p.payload["end_utc"])))
        except (KeyError, TypeError, ValueError):
            continue
    return spans


def _manual(entries: list[store.LogEntry], sleep_min: int) -> list[Observation]:
    by: dict[str, list[store.LogEntry]] = {}
    for e in entries:
        by.setdefault(e.kind, []).append(e)
    sleep = by.get("sleep", [])
    return [
        Observation(
            "quality_time", "quick log", days=tuple(sorted({e.local_date for e in by.get("relationship", [])}))
        ),
        Observation("exercise", "quick log", days=tuple(sorted({e.local_date for e in by.get("exercise", [])}))),
        Observation(
            "sleep",
            "quick log",
            days=tuple(sorted({e.local_date for e in sleep if (e.minutes or 0) >= sleep_min})),
            logged_days=tuple(sorted({e.local_date for e in sleep})),
        ),
        Observation("deep_work", "quick log", count=len(by.get("deep_work", []))),
        Observation("rest", "quick log", count=len(by.get("rest", []))),
    ]


def _local_deadlines(db: sqlite3.Connection, today: date) -> list[int]:
    rows = db.execute(
        "SELECT due_date FROM tasks WHERE status='active' AND priority=1 AND due_date>=? AND due_date<=?",
        (today.isoformat(), (today + timedelta(days=DEADLINE_DAYS)).isoformat()),
    ).fetchall()
    out: list[int] = []
    for r in rows:
        try:
            out.append((date.fromisoformat(str(r["due_date"])[:10]) - today).days)
        except ValueError:
            continue
    return out


def gather(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    settings: Settings,
    readers: Readers | None = None,
    use_sources: bool = True,
) -> BalanceView:
    """Everything the Balance page, the JSON endpoint and the nudge show. Never raises for a source problem."""
    readers = readers or Readers()
    week = week_of(now, tz)
    today = utc_to_local(now.astimezone(UTC), tz).date()
    now_s = int(now.timestamp())
    targets = store.load_targets(db)
    allowed = store.consent(db)
    config = store.load_source_config(db)
    sleep_min = store.sleep_min_minutes(db)
    entries = store.list_log(db, week.start, week.end)

    obs = _manual(entries, sleep_min)
    local_obs, busy = _local_blocks(db, targets, week, now_s)
    obs += local_obs
    deadlines = _local_deadlines(db, today)
    sources: list[SourceLine] = [
        SourceLine("Planner and quick log", True, "in use (always on, stays on this computer)"),
    ]

    # ---- work summary
    if allowed["work"] and use_sources:
        try:
            w = readers.work(config.work_url, config.work_token_file, week.start, today)
        except Exception as exc:  # a source must never take the page down
            w = WorkFacts(False, f"unreadable: {type(exc).__name__}")
        if w.available:
            obs.append(
                Observation("outreach", "work summary", count=w.outreach_sent, reason=w.outreach_reason)
                if w.outreach_sent is not None
                else Observation("outreach", "work summary", reason=w.outreach_reason or "no outreach count")
            )
            deadlines += list(w.deadline_days)
            sources.append(SourceLine("Work summary", True, f"in use (as of {w.as_of})"))
        else:
            obs.append(Observation("outreach", "work summary", reason=w.reason))
            sources.append(SourceLine("Work summary", True, f"unavailable: {w.reason}"))
    else:
        reason = "turned off (switch it on below)" if not allowed["work"] else "not read here"
        obs.append(Observation("outreach", "work summary", reason=reason))
        sources.append(SourceLine("Work summary", allowed["work"], "off" if not allowed["work"] else reason))

    # ---- vitalis
    if allowed["vitalis"] and use_sources:
        try:
            v = readers.vitalis(config.vitalis_path, week, sleep_min)
        except Exception as exc:  # a source must never take the page down
            v = VitalisFacts(
                exercise_reason=f"unreadable: {type(exc).__name__}", sleep_reason=f"unreadable: {type(exc).__name__}"
            )
        if v.exercise_days is not None:
            obs.append(Observation("exercise", "vitalis", days=v.exercise_days))
        else:
            obs.append(Observation("exercise", "vitalis", reason=v.exercise_reason))
        if v.sleep_met_days is not None:
            obs.append(Observation("sleep", "vitalis", days=v.sleep_met_days, logged_days=v.sleep_logged_days))
        else:
            obs.append(Observation("sleep", "vitalis", reason=v.sleep_reason))
        problems = [r for r in (v.exercise_reason, v.sleep_reason) if r]
        sources.append(
            SourceLine(
                "Vitalis counts", True, f"unavailable: {'; '.join(problems)}" if problems else "in use (counts only)"
            )
        )
    else:
        sources.append(
            SourceLine("Vitalis counts", allowed["vitalis"], "off" if not allowed["vitalis"] else "not read here")
        )

    rows = core.build_rows(targets, obs, week, today)
    deadline_days = tuple(sorted(deadlines))
    warning = core.early_warning(rows, deadline_days=deadline_days, week=week, today=today)
    quiet = (settings.quiet_start, settings.quiet_end)
    suggestions = core.suggest_blocks(rows, targets, week, now, tz, [*busy, *_open_proposal_spans(db)], quiet)
    return BalanceView(
        week,
        today,
        targets,
        rows,
        core.weekly_summary(rows, week),
        warning,
        suggestions,
        deadline_days,
        sources,
        allowed,
        config,
        sleep_min / 60,
        entries,
        _late_work(db, targets, week, now_s, tz) if store.late_work_enabled(db) else None,
    )


def to_json(view: BalanceView) -> dict[str, Any]:
    """Read-only JSON: counts, sentences and suggestions. No log entries or labels, no secrets, no file paths."""
    return {
        "schema_version": 1,
        "week": {"start": view.week.start.isoformat(), "end": view.week.end.isoformat(), "tz": view.week.tz},
        "today": view.today.isoformat(),
        "days_left": view.week.days_left(view.today),
        "rows": [
            {
                "metric": r.metric,
                "area": r.area,
                "label": r.label,
                "target": r.target,
                "done": r.done,
                "planned": r.planned,
                "met": r.met,
                "available": r.available,
                "sentence": r.sentence,
                "note": r.note,
            }
            for r in view.rows
        ],
        "summary": view.summary,
        "early_warning": None
        if view.warning is None
        else {"text": view.warning.text, "signals": list(view.warning.signals)},
        "suggestions": [
            {
                "key": s.key,
                "metric": s.metric,
                "title": s.title,
                "start_local": s.start_local,
                "end_local": s.end_local,
                "tz": s.tz,
                "sentence": s.sentence,
            }
            for s in view.suggestions
        ],
        "sources": [{"name": s.name, "enabled": s.enabled, "status": s.status} for s in view.sources],
        "late_work": None if view.late_work is None else core.late_work_line(view.late_work),
    }


class ConfirmRefused(ValueError):
    """The suggestion is no longer available (plain words for the owner)."""


def confirm_suggestion(
    db: sqlite3.Connection, *, key: str, now: datetime, tz: str, settings: Settings, readers: Readers | None = None
) -> str:
    """The owner pressed Confirm: create ONE ordinary `time_block` proposal for a suggestion that is still valid.

    The key is checked against freshly computed suggestions, so a forged or stale key creates nothing. The proposal
    is not a block: it becomes one only when the owner accepts it. Returns the batch id.
    """
    view = gather(db, now=now, tz=tz, settings=settings, readers=readers, use_sources=False)
    chosen = next((s for s in view.suggestions if s.key == key), None)
    if chosen is None:
        raise ConfirmRefused("That suggestion is no longer available. Here is the current list.")
    now_s = int(now.timestamp())
    batch = proposals.new_batch_id()
    payload = {
        "title": chosen.title,
        "kind": "fixed",
        "pinned": 1,
        "time_mode": "floating",
        "tz": chosen.tz,
        "start_utc": chosen.start_utc,
        "end_utc": chosen.end_utc,
        "start_local": chosen.start_local,
        "end_local": chosen.end_local,
        "minutes": (chosen.end_utc - chosen.start_utc) // 60,
        "questions": [],
        "balance_metric": chosen.metric,
    }
    with write_tx(db):
        proposals.create_proposal(db, now_s, batch_id=batch, origin="schedule", kind="time_block", payload=payload)
    return batch
