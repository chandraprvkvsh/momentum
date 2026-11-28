"""Capture -> proposals. The model extracts; this module stores the capture and decides what the user may confirm.

Order of events for `submit_capture`:
1. input checks; the code-side crisis detector runs BEFORE anything is stored (a hit stores only a placeholder);
2. the capture row is stored (raw text kept, `is_paste` computed by code);
3. `llm.tasks.parse_capture(..., now_utc=now)` runs OUTSIDE any database transaction;
4. in one `BEGIN IMMEDIATE` transaction the validated drafts become `proposals` rows with resolved times (via
   `timeutil`), flags (dedupe, conflicts), clarification chips and dependency links. No commitment is written.

Schema note: `captures.status` has no `safety_hold` value, so a held capture is stored as status `done` with
`error='safety_hold'` and a placeholder text; `capture_status()` maps it back to `safety_hold`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from pydantic import TypeAdapter, ValidationError

from momentum import safety
from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM, Ambiguity, Conflict, PartOfDay, PlanTask, Prefs, ResolvedTime, WhenSpec
from momentum.llm import backstop, chunking, injection, schemas, tasks, trace
from momentum.llm.chunking import NON_ENGLISH_MESSAGE
from momentum.llm.tasks import Draft
from momentum.llm.validate import Clarification
from momentum.planner.conflicts import detect_dependency_inversions
from momentum.planner.dedupe import ActiveReminder, ActiveTitle, find_duplicate, find_duplicate_reminder
from momentum.services import context, proposals
from momentum.timeutil.recurrence import (
    RecurSpecError,
    dtstart_for,
    next_occurrence,
    rule_warnings,
    spec_to_rrule,
)
from momentum.timeutil.whenspec import WhenSpecError, resolve_when
from momentum.timeutil.zones import InvalidZoneError, utc_to_local, validate_zone

__all__ = [
    "FALLBACK_ACTIONS",
    "FALLBACK_TEXT",
    "HELD_TEXT",
    "CaptureOutcome",
    "Resolution",
    "ambiguity_question",
    "answer_chip",
    "capture_status",
    "crisis_screen",
    "date_chips",
    "day_chips",
    "domain_when",
    "make_question",
    "minute_chips",
    "pod_chips",
    "resolve_spec",
    "retry_capture",
    "run_context_capture",
    "spec_context",
    "submit_capture",
    "time_fields",
]

log = logging.getLogger(__name__)

FALLBACK_TEXT = "Saved. Couldn't structure it. [Try again] [Add manually]"
FALLBACK_ACTIONS = ("Try again", "Add manually")
HELD_TEXT = "[held for safety; text not stored]"
PRIVATE_NOTICE = "Some text looked private (a password, code or number), so it was not saved."
SOURCES = ("text", "voice", "review")
MAX_TEXT = 8000
MINUTE_CHIPS = (15, 30, 60, 120)
PARTS_OF_DAY = ("morning", "afternoon", "evening")
ENERGY_FACTORS = {"low": 0.7, "very_low": 0.5}
_LOCAL = "%Y-%m-%dT%H:%M"
_WHEN_ADAPTER: TypeAdapter[Any] = TypeAdapter(schemas.WhenSpec)
_DAY_KEY = {"goal": "target_date"}


@dataclass(slots=True)
class CaptureOutcome:
    capture_id: int
    status: str
    """proposed, done, failed or safety_hold."""
    batch_id: str | None = None
    proposal_ids: list[int] = field(default_factory=list)
    message: str | None = None
    actions: tuple[str, ...] = ()
    is_paste: bool = False
    accept_all_allowed: bool = False
    notices: list[str] = field(default_factory=list)
    flagged: bool = False
    flag_notice: str | None = None
    questions: list[str] = field(default_factory=list)


def capture_status(row: sqlite3.Row) -> str:
    """The logical status of a capture row (maps the stored `error='safety_hold'` marker)."""
    return "safety_hold" if row["error"] == "safety_hold" else str(row["status"])


# --------------------------------------------------------------------------- time resolution helpers


@dataclass(frozen=True, slots=True)
class Resolution:
    spec: WhenSpec
    resolved: ResolvedTime | None = None
    ambiguity: Ambiguity | None = None
    error: str | None = None


def domain_when(spec_json: Mapping[str, Any] | None) -> WhenSpec | None:
    """A WhenSpec dict (the model's JSON form) as the dataclass `resolve_when` takes; None when unusable."""
    if not spec_json:
        return None
    try:
        return schemas.to_when_spec(_WHEN_ADAPTER.validate_python(dict(spec_json)))
    except (ValidationError, ValueError, TypeError):
        return None


def resolve_spec(spec: WhenSpec | None, now: datetime, tz: str, prefs: Prefs) -> Resolution | None:
    """Resolve with `timeutil`; an ambiguity or an error is reported, never guessed away."""
    if spec is None:
        return None
    try:
        out = resolve_when(spec, now, tz, prefs)
    except WhenSpecError as exc:
        return Resolution(spec, error=str(exc))
    if isinstance(out, Ambiguity):
        return Resolution(spec, ambiguity=out)
    return Resolution(spec, resolved=out)


def time_fields(res: Resolution) -> dict[str, Any]:
    """`due_*` payload fields from a resolved time (date-only specs leave the time empty)."""
    assert res.resolved is not None  # noqa: S101 - callers check
    r = res.resolved
    out: dict[str, Any] = {
        "due_date": r.local.date().isoformat(),
        "due_time": None if r.date_only else r.local.strftime("%H:%M"),
    }
    if res.spec.tz:
        out.update(due_tz=res.spec.tz, time_mode="fixed_zone")
    return out


def spec_context(spec: WhenSpec) -> dict[str, Any]:
    return {"time": spec.time, "part_of_day": spec.part_of_day, "tz": spec.tz}


def ambiguity_question(field_: str, res: Resolution) -> dict[str, Any]:
    """Two (or more) candidate dates as chips; blocking, because nothing may be scheduled on a guess."""
    assert res.ambiguity is not None  # noqa: S101 - callers check
    return make_question(
        field_,
        field_,
        "date",
        "Which date did you mean?",
        date_chips(res.ambiguity.candidates),
        blocking=True,
        ctx=spec_context(res.spec),
    )


def _label(day: date) -> str:
    return f"{day:%a} {day.day} {day:%b} {day.year}"


def date_chips(days: Sequence[date]) -> list[dict[str, Any]]:
    return [{"label": _label(d), "value": d.isoformat()} for d in days]


def day_chips(today: date, count: int = 5) -> list[dict[str, Any]]:
    chips = date_chips([today + timedelta(days=i) for i in range(count)])
    chips[0]["label"], chips[1]["label"] = "Today", "Tomorrow"
    return chips


def pod_chips(prefs: Prefs) -> list[dict[str, Any]]:
    return [{"label": f"{p.capitalize()} ({prefs.part_of_day_times[p]})", "value": p} for p in PARTS_OF_DAY]


def minute_chips() -> list[dict[str, Any]]:
    return [{"label": f"{m} min", "value": m} for m in MINUTE_CHIPS]


def make_question(
    qid: str,
    field_: str,
    kind: str,
    text: str,
    chips: list[dict[str, Any]],
    *,
    blocking: bool,
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": qid,
        "field": field_,
        "kind": kind,
        "question": text,
        "chips": chips,
        "blocking": blocking,
        "answered": False,
        "ctx": dict(ctx or {}),
    }


# --------------------------------------------------------------------------- recurrence


def _first_start(freq: str, byweekday: Sequence[str], today: date) -> date:
    if freq == "weekly" and byweekday:
        codes = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
        wanted = {codes.index(c) for c in byweekday}
        for i in range(7):
            if (today + timedelta(days=i)).weekday() in wanted:
                return today + timedelta(days=i)
    return today


def recurrence_payload(spec_json: Mapping[str, Any], now: datetime, tz: str, prefs: Prefs) -> dict[str, Any] | None:
    """RRULE, first `dtstart_local`, zone/mode and warnings for a RecurSpec dict; None when it is unusable."""
    try:
        spec = schemas.to_recur_spec(schemas.RecurSpec.model_validate(dict(spec_json)))
        rrule = spec_to_rrule(spec)
        zone = spec.tz or tz
        validate_zone(zone)
    except (ValidationError, RecurSpecError, InvalidZoneError, ValueError):
        return None
    start = _first_start(spec.freq, spec.byweekday, utc_to_local(now, zone).date())
    return {
        "rrule": rrule,
        "dtstart_local": dtstart_for(spec, start, prefs),
        "tz": zone,
        "time_mode": "fixed_zone" if spec.tz else "floating",
        "warnings": [{"code": w.code, "message": w.message, "suggestion": w.suggestion} for w in rule_warnings(rrule)],
    }


# --------------------------------------------------------------------------- storing captures


def _validate_input(text: str, source: str, tz: str) -> None:
    if not text.strip():
        raise ValueError("The capture is empty.")
    if len(text) > MAX_TEXT:
        raise ValueError(f"The capture is too long ({len(text)} characters; the limit is {MAX_TEXT}).")
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}; expected one of {', '.join(SOURCES)}")
    try:
        validate_zone(tz)
    except InvalidZoneError as exc:
        raise ValueError(str(exc)) from exc


def _held(db: sqlite3.Connection, capture_id: int, region: str, now_s: int) -> CaptureOutcome:
    """Erase any stored text and report the fixed supportive copy (no proposals)."""
    with write_tx(db):
        repo.update_row(db, "captures", capture_id, {"raw_text": HELD_TEXT, "status": "done", "error": "safety_hold"})
    return CaptureOutcome(capture_id, "safety_hold", message=safety.crisis_copy(region).text)


def crisis_screen(db: sqlite3.Connection, text: str, llm: LLM, now: datetime, *, capture_id: int | None = None) -> bool:
    """True when the text must be held: the code detector hits, or the model backstop says crisis (add-only).

    Runs before `parse_capture` and before `voice_cleanup`. A code hit makes no model call. If the backstop cannot
    answer, the code verdict stands and one `backstop_unavailable` event (keyed hash, no text) is written to
    `audit_log` (`table_name='safety_backstop'`, `row_id` = the capture id, 0 when there is none)."""
    clean = injection.sanitise_user_text(text)
    if safety.detect_crisis(clean).hit:
        return True
    outcome = backstop.run_backstop(clean, llm)
    if outcome.events:
        with write_tx(db):
            for event in outcome.events:
                repo.write_audit(
                    db,
                    int(now.timestamp()),
                    table_name="safety_backstop",
                    row_id=capture_id or 0,
                    action="insert",
                    actor="system",
                    diff={
                        "event": event.rule_id,
                        "reason": event.reason,
                        "action": event.action,
                        "ruleset": event.ruleset_version,
                        "excerpt_hash": event.excerpt_hash,
                    },
                )
    return backstop.merge(False, outcome)


def _failed(
    db: sqlite3.Connection, capture_id: int, error: str, message: str, actions: tuple[str, ...]
) -> CaptureOutcome:
    with write_tx(db):
        repo.update_row(db, "captures", capture_id, {"status": "failed", "error": error})
    return CaptureOutcome(capture_id, "failed", message=message, actions=actions)


def _begin(
    db: sqlite3.Connection, text: str, source: str, tz: str, now: datetime, region: str
) -> tuple[int, bool, CaptureOutcome | None]:
    """Store the capture. A code-detected crisis stores a placeholder instead of the text and ends here."""
    _validate_input(text, source, tz)
    now_s = int(now.timestamp())
    if safety.detect_crisis(injection.sanitise_user_text(text)).hit:
        with write_tx(db):
            cid = repo.insert_capture(
                db, now_s, source=source, raw_text=HELD_TEXT, is_paste=0, tz=tz, status="done", error="safety_hold"
            )
        return cid, False, CaptureOutcome(cid, "safety_hold", message=safety.crisis_copy(region).text)
    paste = chunking.is_paste(injection.sanitise_user_text(text))
    with write_tx(db):
        cid = repo.insert_capture(db, now_s, source=source, raw_text=text, is_paste=int(paste), tz=tz, status="parsing")
    return cid, paste, None


def _last_call_id(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT COALESCE(max(id), 0) FROM llm_calls").fetchone()[0])


def _call_since(db: sqlite3.Connection, task: str, before: int) -> int | None:
    row = db.execute("SELECT max(id) FROM llm_calls WHERE task=? AND id>?", (task, before)).fetchone()
    return None if row is None or row[0] is None else int(row[0])


# --------------------------------------------------------------------------- building proposals


def reminder_when_key(payload: Mapping[str, Any]) -> str | None:
    """When a reminder proposal fires, for duplicate checks: local time, local day, or a recurrence key."""
    rec = payload.get("recurrence")
    if rec:
        return f"rec:{rec['rrule']}|{str(rec['dtstart_local'])[11:16]}"
    return payload.get("fire_local") or payload.get("fire_date")


def open_reminders(db: sqlite3.Connection, today: date) -> list[ActiveReminder]:
    """Active reminders that can still fire: recurring ones, and one-off ones due today or later."""
    out: list[ActiveReminder] = []
    for r in repo.list_reminders(db, active=1):
        if r["recurrence_id"] is not None:
            rec = repo.get_row(db, "recurrences", r["recurrence_id"])
            if rec is not None:
                out.append(
                    ActiveReminder(r["id"], r["title"], f"rec:{rec['rrule']}|{str(rec['dtstart_local'])[11:16]}")
                )
        elif r["fire_local"] and str(r["fire_local"])[:10] >= today.isoformat():
            out.append(ActiveReminder(r["id"], r["title"], str(r["fire_local"])))
    return out


@dataclass(slots=True)
class _Built:
    kind: str
    payload: dict[str, Any]
    conflicts: list[Conflict] = field(default_factory=list)
    dedupe_of: int | None = None
    due: date | None = None


class _Builder:
    def __init__(self, db: sqlite3.Connection, now: datetime, tz: str) -> None:
        self.db, self.now, self.tz = db, now, tz
        self.prefs = context.get_prefs(db)
        self.settings: Settings = context.get_settings(db)
        self.today = utc_to_local(now, tz).date()
        self.active = [
            ActiveTitle(r["id"], r["title"], date.fromisoformat(r["due_date"]) if r["due_date"] else None)
            for r in repo.list_tasks(db, status="active")
        ]
        self.reminders = open_reminders(db, self.today)

    def resolve(self, spec_json: Mapping[str, Any] | None) -> Resolution | None:
        return resolve_spec(domain_when(spec_json), self.now, self.tz, self.prefs)

    def ambiguity_question(self, field_: str, res: Resolution) -> dict[str, Any]:
        return ambiguity_question(field_, res)

    def model_questions(
        self, questions: list[dict[str, Any]], asked: Sequence[Clarification], payload: Mapping[str, Any], date_key: str
    ) -> None:
        have = {q["id"] for q in questions}
        for q in asked:
            if q.field == "estimate":
                if "estimate" not in have and payload.get("estimate_min") is None:
                    questions.append(
                        make_question("estimate", "estimate", "minutes", q.question, minute_chips(), blocking=False)
                    )
                    have.add("estimate")
            elif q.question == "What time?":
                if "time" not in have:
                    base = payload.get(date_key) or self.today.isoformat()
                    questions.append(
                        make_question(
                            "time",
                            q.field,
                            "part_of_day",
                            q.question,
                            pod_chips(self.prefs),
                            blocking=False,
                            ctx={"date": base},
                        )
                    )
                    have.add("time")
            elif (
                q.field in ("when", "due")
                and q.field not in have
                and not payload.get(date_key)
                and not payload.get("when_local")
            ):
                questions.append(
                    make_question(q.field, q.field, "date", q.question, day_chips(self.today), blocking=False)
                )
                have.add(q.field)

    def recurrence(self, p: Mapping[str, Any]) -> dict[str, Any] | None:
        if not p.get("recurrence"):
            return None
        return recurrence_payload(p["recurrence"], self.now, self.tz, self.prefs)

    def dedupe(self, title: str, due: date | None) -> tuple[int | None, dict[str, Any] | None]:
        match = find_duplicate(title, due, self.active)
        if match is None:
            return None, None
        return match.dedupe_of_task_id, {"rule": match.rule, "score": match.score, "task_id": match.dedupe_of_task_id}

    def dedupe_reminder(self, payload: dict[str, Any]) -> None:
        """Flag a reminder that repeats an open reminder or one earlier in this batch (default action: skip)."""
        when = reminder_when_key(payload)
        match = find_duplicate_reminder(payload["title"], when, self.reminders)
        if when is not None:
            self.reminders.append(ActiveReminder(None, payload["title"], when))
        payload.pop("dedupe", None)
        payload.pop("dedupe_action", None)
        if match is not None:
            payload["dedupe_action"] = "skip"
            payload["dedupe"] = {"rule": "reminder", "score": match.score, "reminder_id": match.reminder_id}

    # ---- kinds

    def task(self, d: Draft, asked: Sequence[Clarification]) -> _Built:
        p = d.payload
        payload: dict[str, Any] = {"title": p["title"], "priority": 2}
        for key in ("next_action", "mvv", "energy", "goal_hint", "depends_on_quote"):
            if p.get(key):
                payload[key] = p[key]
        if p.get("estimate_minutes") is not None:
            payload["estimate_min"] = max(5, min(480, int(p["estimate_minutes"])))
        questions: list[dict[str, Any]] = []
        rec = self.recurrence(p)
        due, when = self.resolve(p.get("due")), self.resolve(p.get("when"))
        for name, res in (("due", due), ("when", when)):
            if res is not None and res.ambiguity is not None:
                questions.append(self.ambiguity_question(name, res))
        if when is not None and when.resolved is not None:
            r = when.resolved
            payload["when_local"] = r.local.strftime("%Y-%m-%d" if r.date_only else _LOCAL)
        if rec is not None:
            payload["recurrence"] = rec
        elif due is not None and due.resolved is not None:
            payload.update(time_fields(due))
        elif when is not None and when.resolved is not None:
            payload.update(time_fields(when))  # a task's own time doubles as its due time
        self.model_questions(questions, asked, payload, "due_date")
        if payload.get("estimate_min") is None and "estimate" not in {q["id"] for q in questions}:
            questions.append(
                make_question(
                    "estimate", "estimate", "minutes", "How long will it take?", minute_chips(), blocking=False
                )
            )
        payload["questions"] = questions
        due_date = date.fromisoformat(payload["due_date"]) if payload.get("due_date") else None
        dedupe_of, info = self.dedupe(p["title"], due_date)
        if info is not None:
            payload["dedupe_action"], payload["dedupe"] = "skip", info
        flags = [Conflict("dependency_unlinked", q.question) for q in asked if q.field == "dependency"]
        timed = due if due is not None and due.resolved is not None else when
        if rec is None and timed is not None and timed.resolved is not None and not timed.resolved.date_only:
            flags += proposals.fixed_block_conflicts(
                self.db, at_utc=timed.resolved.utc, tz=timed.resolved.tz, title=p["title"]
            )
        return _Built("task", payload, conflicts=flags, dedupe_of=dedupe_of, due=due_date)

    def reminder(self, d: Draft, asked: Sequence[Clarification]) -> _Built:
        p = d.payload
        payload: dict[str, Any] = {"title": p["title"], "class": "explicit", "tz": self.tz, "time_mode": "floating"}
        questions: list[dict[str, Any]] = []
        conflicts: list[Conflict] = []
        rec = self.recurrence(p)
        if rec is not None:
            payload["recurrence"] = rec
            payload["tz"], payload["time_mode"] = rec["tz"], rec["time_mode"]
            nxt = next_occurrence(rec["rrule"], rec["dtstart_local"], rec["tz"], self.now)
            if nxt is not None:
                conflicts += proposals.quiet_conflicts(self.db, fire_utc=nxt.utc, tz=rec["tz"], title=p["title"])
        else:
            res = self.resolve(p.get("when") or p.get("due"))
            if res is not None and res.ambiguity is not None:
                questions.append(self.ambiguity_question("when", res))
            elif res is not None and res.resolved is not None and not res.resolved.date_only:
                r = res.resolved
                payload.update(
                    fire_local=r.local.strftime(_LOCAL),
                    fire_utc=int(r.utc.timestamp()),
                    dst_adjusted=r.dst_adjusted,
                    tz=r.tz,
                )
                if res.spec.tz:
                    payload["time_mode"] = "fixed_zone"
                conflicts += proposals.quiet_conflicts(self.db, fire_utc=r.utc, tz=r.tz, title=p["title"])
                conflicts += proposals.fixed_block_conflicts(self.db, at_utc=r.utc, tz=r.tz, title=p["title"])
            elif res is not None and res.resolved is not None:
                day = res.resolved.local.date().isoformat()
                payload["fire_date"] = day
                if res.spec.tz:
                    payload["tz"], payload["time_mode"] = res.spec.tz, "fixed_zone"
                questions.append(
                    make_question(
                        "time",
                        "when",
                        "part_of_day",
                        "What time?",
                        pod_chips(self.prefs),
                        blocking=True,
                        ctx={"date": day, "tz": res.spec.tz},
                    )
                )
            else:
                questions.append(
                    make_question("when", "when", "date", "Which day?", day_chips(self.today), blocking=True)
                )
        payload["questions"] = questions
        self.dedupe_reminder(payload)
        return _Built("reminder", payload, conflicts=conflicts)

    def goal(self, d: Draft, asked: Sequence[Clarification]) -> _Built:
        p = d.payload
        payload: dict[str, Any] = {"statement": p["title"][:300], "review_cadence": "weekly"}
        if p.get("goal_hint"):
            payload["goal_hint"] = p["goal_hint"]
        questions: list[dict[str, Any]] = []
        res = self.resolve(p.get("due") or p.get("when"))
        if res is not None and res.ambiguity is not None:
            questions.append(self.ambiguity_question("due", res))
        elif res is not None and res.resolved is not None:
            payload["target_date"] = res.resolved.local.date().isoformat()
        payload["questions"] = questions
        return _Built("goal", payload)

    def project(self, d: Draft) -> _Built:
        payload: dict[str, Any] = {"title": d.payload["title"], "questions": []}
        if d.payload.get("goal_hint"):
            payload["goal_hint"] = d.payload["goal_hint"]
        return _Built("project", payload)

    def energy(self, drafts: Sequence[Draft]) -> dict[str, Any]:
        """One capacity change for every energy signal in the capture (the lowest factor, the widest period)."""
        factor = min(ENERGY_FACTORS[str(d.payload.get("energy_level", "low"))] for d in drafts)
        whole_week = any(d.payload.get("period", "this_week") != "today" for d in drafts)
        monday = self.today - timedelta(days=self.today.weekday())
        start, end = (monday, monday + timedelta(days=6)) if whole_week else (self.today, self.today)
        year, week, _ = self.today.isocalendar()
        return {
            "cap_factor": factor,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "reason": "Low energy noted",
            "iso_week": f"{year}-W{week:02d}",
            "scope": "this_week" if whole_week else "today",
            "questions": [],
        }


_SECTION_HINTS = (
    ("energy", ("energy", "sharp", "foggy", "tired", "focus", "alert", "sluggish")),
    ("routines", ("every", "usually", "routine", "always", "daily", "weekly")),
    ("commitments", ("kids", "children", "school", "shift", "job", "class", "commit")),
    ("constraints", ("can't", "cannot", "unavailable", "not available", "only")),
)


def _guess_section(text: str) -> str:
    low = text.lower()
    for section, words in _SECTION_HINTS:
        if any(w in low for w in words):
            return section
    return "other"


def _span_quote(text: str, d: Draft) -> tuple[str | None, tuple[int, int] | None]:
    """The user's own words for the highlight: the exact stretch of the stored text when it can be found."""
    span = trace.find_span(d.source_quote, text) if d.source_quote else None
    span = span or d.span
    if span is not None and 0 <= span[0] < span[1] <= len(text):
        return text[span[0] : span[1]], span
    return d.source_quote, span


def _insert_all(
    db: sqlite3.Connection,
    builder: _Builder,
    result: tasks.ParseCaptureResult,
    *,
    text: str,
    capture_id: int,
    batch: str,
    call_id: int | None,
    flagged: bool,
) -> tuple[list[int], list[str]]:
    now_s = int(builder.now.timestamp())
    built: dict[int, _Built] = {}
    energy: list[Draft] = []
    notices: list[str] = []
    asked_by_item: dict[int, list[Clarification]] = {}
    for q in result.questions:
        asked_by_item.setdefault(q.item_index, []).append(q)
    for idx, d in enumerate(result.drafts):
        asked = asked_by_item.get(idx, [])
        if d.kind not in ("energy_signal", "note") and (
            injection.find_secrets(str(d.payload.get("title", ""))) or injection.find_secrets(d.source_quote or "")
        ):
            if PRIVATE_NOTICE not in notices:  # a secret never becomes a proposal (the raw capture is the user's own)
                notices.append(PRIVATE_NOTICE)
            continue
        if d.kind == "task":
            built[idx] = builder.task(d, asked)
        elif d.kind == "reminder":
            built[idx] = builder.reminder(d, asked)
        elif d.kind == "goal":
            built[idx] = builder.goal(d, asked)
        elif d.kind == "project":
            built[idx] = builder.project(d)
        elif d.kind == "energy_signal":
            energy.append(d)
        elif d.kind == "context_update":
            quote, _span = _span_quote(text, d)
            body = quote or d.payload.get("title", "")
            if injection.find_secrets(body):
                if PRIVATE_NOTICE not in notices:
                    notices.append(PRIVATE_NOTICE)
                continue
            built[idx] = _Built("context_update", {"section": _guess_section(body), "text": body, "questions": []})
        # kind 'note': kept only in the capture's own text, never a commitment
    # dependency inversions need both ends' due dates
    for a, b in result.dependencies:
        if a in built and b in built and built[a].kind == "task" and built[b].kind == "task":
            pair = [
                PlanTask(a, built[a].payload["title"], 30, due_date=built[a].due, depends_on=(b,)),
                PlanTask(b, built[b].payload["title"], 30, due_date=built[b].due),
            ]
            built[a].conflicts += detect_dependency_inversions(pair)
    ids: dict[int, int] = {}
    for idx in sorted(built):
        item = built[idx]
        d = result.drafts[idx]
        quote, span = _span_quote(text, d)
        if flagged:
            item.payload["capture_flagged"] = True
        ids[idx] = proposals.create_proposal(
            db,
            now_s,
            batch_id=batch,
            origin="capture",
            kind=item.kind,
            payload=item.payload,
            capture_id=capture_id,
            source_quote=quote,
            span=span,
            dedupe_of_task_id=item.dedupe_of,
            conflicts=item.conflicts,
            llm_call_id=call_id,
        )
    for a, b_idx in result.dependencies:
        if a in ids and b_idx in ids and built[a].kind == "task" and built[b_idx].kind == "task":
            payload = dict(built[a].payload, depends_on_proposal_id=ids[b_idx])
            repo.update_row(db, "proposals", ids[a], {"payload_json": _dump(payload)})
    out = [ids[i] for i in sorted(ids)]
    if energy:
        quote, span = _span_quote(text, energy[0])
        payload = builder.energy(energy)
        if flagged:
            payload["capture_flagged"] = True
        out.append(
            proposals.create_proposal(
                db,
                now_s,
                batch_id=batch,
                origin="energy",
                kind="capacity_change",
                payload=payload,
                capture_id=capture_id,
                source_quote=quote,
                span=span,
                llm_call_id=call_id,
            )
        )
    return out, notices


def _dump(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _drop_notices(drops: Sequence[Any]) -> list[str]:
    traced = sum(1 for d in drops if d.reason == "trace")
    if not traced:
        return []
    noun = "item couldn't" if traced == 1 else "items couldn't"
    return [f"{traced} {noun} be traced to what you said; not added"]


def _finish_outcome(
    db: sqlite3.Connection,
    capture_id: int,
    ids: list[int],
    batch: str | None,
    *,
    paste: bool,
    result: tasks.TaskResult,
    notices: list[str],
) -> CaptureOutcome:
    status = "proposed" if ids else "done"
    with write_tx(db):
        repo.update_row(db, "captures", capture_id, {"status": status, "error": None})
    out = CaptureOutcome(
        capture_id,
        status,
        batch_id=batch if ids else None,
        proposal_ids=ids,
        is_paste=paste,
        notices=notices,
        flagged=result.flagged,
        flag_notice=result.flag_notice,
    )
    out.accept_all_allowed = bool(ids) and proposals.accept_all_state(db, batch or "").allowed
    return out


# --------------------------------------------------------------------------- submit / retry


def _sections_and_goals(db: sqlite3.Connection) -> tuple[list[str], list[str]]:
    sections = [f"{s.section}: {s.body}" for s in sorted(context.get_sections(db), key=lambda s: s.updated_utc)]
    goals = [r["statement"] for r in repo.list_goals(db, status="active")]
    return sections, goals


def _run_parse(
    db: sqlite3.Connection,
    capture_id: int,
    text: str,
    paste: bool,
    source: str,
    tz: str,
    now: datetime,
    llm: LLM,
    reasoning: str,
    region: str,
) -> CaptureOutcome:
    now_s = int(now.timestamp())
    if crisis_screen(db, text, llm, now, capture_id=capture_id):
        return _held(db, capture_id, region, now_s)
    sections, goals = _sections_and_goals(db)
    before = _last_call_id(db)
    try:
        result = tasks.parse_capture(
            text,
            llm=llm,
            today=utc_to_local(now, tz).date(),
            tz=tz,
            life_context_sections=sections,
            goals=goals,
            speech=source == "voice",
            now_utc=now,
            reasoning=reasoning,
            region=region,
        )
    except Exception as exc:  # the client never raises on bad output; this is a transport or programming error
        log.warning("parse_capture raised %s", type(exc).__name__)
        return _failed(db, capture_id, "llm_error", FALLBACK_TEXT, FALLBACK_ACTIONS)
    if result.status == "crisis":
        return _held(db, capture_id, region, now_s)
    if result.status == "non_english":
        return _failed(db, capture_id, "non_english", NON_ENGLISH_MESSAGE, ())
    if result.status in ("failed", "invalid"):
        return _failed(db, capture_id, result.status, FALLBACK_TEXT, FALLBACK_ACTIONS)
    call_id = _call_since(db, "parse_capture", before)
    batch = proposals.new_batch_id()
    builder = _Builder(db, now, tz)
    with write_tx(db):
        ids, notices = _insert_all(
            db, builder, result, text=text, capture_id=capture_id, batch=batch, call_id=call_id, flagged=result.flagged
        )
    return _finish_outcome(
        db, capture_id, ids, batch, paste=paste, result=result, notices=[*_drop_notices(result.drops), *notices]
    )


def submit_capture(
    db: sqlite3.Connection,
    text: str,
    source: str,
    tz: str,
    now: datetime,
    llm: LLM,
    *,
    reasoning: str = "none",
    region: str = "US",
) -> CaptureOutcome:
    """Store a capture and turn what the model finds into open proposals. Never writes a commitment."""
    capture_id, paste, held = _begin(db, text, source, tz, now, region)
    if held is not None:
        return held
    return _run_parse(db, capture_id, text, paste, source, tz, now, llm, reasoning, region)


def retry_capture(
    db: sqlite3.Connection, capture_id: int, now: datetime, llm: LLM, *, reasoning: str = "none", region: str = "US"
) -> CaptureOutcome:
    """[Try again] on a failed capture: parse the stored text once more."""
    row = repo.get_capture(db, capture_id)
    if row is None:
        raise LookupError(f"no capture {capture_id}")
    if row["status"] not in ("failed", "new", "parsing") or capture_status(row) == "safety_hold":
        raise ValueError("Only a failed capture can be tried again.")
    with write_tx(db):
        repo.update_row(db, "captures", capture_id, {"status": "parsing", "error": None})
    return _run_parse(
        db, capture_id, row["raw_text"], bool(row["is_paste"]), row["source"], row["tz"], now, llm, reasoning, region
    )


# --------------------------------------------------------------------------- context intake capture


def run_context_capture(
    db: sqlite3.Connection, text: str, source: str, tz: str, now: datetime, llm: LLM, *, reasoning: str, region: str
) -> CaptureOutcome:
    capture_id, paste, held = _begin(db, text, source, tz, now, region)
    if held is not None:
        return held
    now_s = int(now.timestamp())
    if crisis_screen(db, text, llm, now, capture_id=capture_id):
        return _held(db, capture_id, region, now_s)
    existing = {s.section: s.body for s in context.get_sections(db)}
    before = _last_call_id(db)
    try:
        result = tasks.context_intake(
            text,
            llm=llm,
            today=utc_to_local(now, tz).date(),
            tz=tz,
            existing=existing,
            speech=source == "voice",
            reasoning=reasoning,
            region=region,
        )
    except Exception as exc:  # see _run_parse
        log.warning("context_intake raised %s", type(exc).__name__)
        return _failed(db, capture_id, "llm_error", FALLBACK_TEXT, FALLBACK_ACTIONS)
    if result.status == "crisis":
        return _held(db, capture_id, region, now_s)
    if result.status == "non_english":
        return _failed(db, capture_id, "non_english", NON_ENGLISH_MESSAGE, ())
    if result.status in ("failed", "invalid"):
        return _failed(db, capture_id, result.status, FALLBACK_TEXT, FALLBACK_ACTIONS)
    call_id = _call_since(db, "context_intake", before)
    batch = proposals.new_batch_id()
    ids: list[int] = []
    with write_tx(db):
        for d in result.drafts:
            quote, span = _span_quote(text, d)
            section, body = d.payload["section"], d.payload["text"]
            conflicts: list[dict[str, Any]] = []
            current = existing.get(section)
            if current is not None and len(current) + 1 + len(body) > context.MAX_BODY:
                conflicts.append(
                    {"kind": "section_too_long", "detail": f"'{section}' would pass 8,000 characters", "ids": []}
                )
            payload: dict[str, Any] = {"section": section, "text": body, "questions": []}
            if result.flagged:
                payload["capture_flagged"] = True
            ids.append(
                proposals.create_proposal(
                    db,
                    now_s,
                    batch_id=batch,
                    origin="capture",
                    kind="context_update",
                    payload=payload,
                    capture_id=capture_id,
                    source_quote=quote,
                    span=span,
                    conflicts=conflicts,
                    llm_call_id=call_id,
                )
            )
    notices = _drop_notices(result.drops)
    if result.skipped_private:
        notices.append(PRIVATE_NOTICE)
    out = _finish_outcome(db, capture_id, ids, batch, paste=paste, result=result, notices=notices)
    out.questions = list(result.questions)
    return out


# --------------------------------------------------------------------------- answering chips


def _apply_when(prop_kind: str, payload: dict[str, Any], q: Mapping[str, Any], res: Resolution) -> None:
    r = res.resolved
    assert r is not None  # noqa: S101
    if prop_kind == "reminder":
        if r.date_only:
            payload["fire_date"] = r.local.date().isoformat()
            if not any(x["id"] == "time" for x in payload["questions"]):
                payload["questions"].append(
                    make_question(
                        "time",
                        "when",
                        "part_of_day",
                        "What time?",
                        [],
                        blocking=True,
                        ctx={"date": payload["fire_date"], "tz": res.spec.tz},
                    )
                )  # chips are filled by the caller
            return
        payload.update(
            fire_local=r.local.strftime(_LOCAL), fire_utc=int(r.utc.timestamp()), dst_adjusted=r.dst_adjusted, tz=r.tz
        )
        payload.pop("fire_date", None)
        if res.spec.tz:
            payload["time_mode"] = "fixed_zone"
    elif prop_kind == "goal":
        payload[_DAY_KEY["goal"]] = r.local.date().isoformat()
    elif prop_kind == "task":
        if q["field"] == "when":
            payload["when_local"] = r.local.strftime("%Y-%m-%d" if r.date_only else _LOCAL)
            if not payload.get("due_date"):
                payload.update(time_fields(res))
        elif q["kind"] == "part_of_day":
            payload["due_date"], payload["due_time"] = r.local.date().isoformat(), r.local.strftime("%H:%M")
        else:
            payload.update(time_fields(res))
    elif prop_kind == "defer":
        payload.update(time_fields(res))


def answer_chip(
    db: sqlite3.Connection, proposal_id: int, question_id: str, value: Any, *, now: datetime, tz: str | None = None
) -> proposals.Proposal:
    """Answer one clarification chip and re-resolve through `timeutil`. The value must be one of the offered chips."""
    prop = proposals.get_proposal(db, proposal_id)
    if prop is None:
        raise LookupError(f"no proposal {proposal_id}")
    if prop.status != "proposed":
        raise proposals.AlreadyDecided(f"proposal {proposal_id} is already {prop.status}")
    payload = dict(prop.payload)
    payload["questions"] = [dict(q) for q in payload.get("questions", [])]
    q = next((x for x in payload["questions"] if x["id"] == question_id), None)
    if q is None:
        raise ValueError(f"no question {question_id!r} on this proposal")
    prefs = context.get_prefs(db)
    if value not in [c["value"] for c in q["chips"] or pod_chips(prefs)] or isinstance(value, bool):
        raise ValueError(f"{value!r} is not one of the offered chips")
    cap = None if prop.capture_id is None else repo.get_capture(db, prop.capture_id)
    zone = tz or (cap["tz"] if cap is not None else context.get_current_tz(db, "UTC"))
    conflicts_update: dict[str, Any] = {}
    if q["kind"] == "minutes":
        payload["estimate_min"] = int(value)
    else:
        ctx = q.get("ctx", {})
        if q["kind"] == "date":
            spec = WhenSpec(
                type="date", date=str(value), time=ctx.get("time"), part_of_day=ctx.get("part_of_day"), tz=ctx.get("tz")
            )
        else:
            spec = WhenSpec(
                type="date",
                date=ctx.get("date") or utc_to_local(now, zone).date().isoformat(),
                part_of_day=cast(PartOfDay, str(value)),
                tz=ctx.get("tz"),
            )
        res = resolve_spec(spec, now, zone, prefs)
        if res is None or res.resolved is None:
            raise ValueError("That answer could not be resolved to a time.")
        _apply_when(prop.kind, payload, q, res)
        for question in payload["questions"]:
            if question["kind"] == "part_of_day" and not question["chips"]:
                question["chips"] = pod_chips(prefs)
        if prop.kind == "reminder" and payload.get("fire_utc") and payload.get("fire_local"):
            found = proposals.quiet_conflicts(
                db,
                fire_utc=datetime.fromtimestamp(payload["fire_utc"], UTC),
                tz=str(payload["tz"]),
                title=payload["title"],
            )
            conflicts_update["conflicts_json"] = _dump(proposals.conflicts_to_json(found)) if found else None
            earlier = payload.get("dedupe") or {}
            if earlier.get("reminder_id", 0) is not None:  # a same-batch flag (no id) is kept: the batch is not re-read
                moment = reminder_when_key(payload)
                known = find_duplicate_reminder(
                    payload["title"], moment, open_reminders(db, utc_to_local(now, zone).date())
                )
                payload.pop("dedupe", None)
                payload.pop("dedupe_action", None)
                if known is not None:
                    payload["dedupe_action"] = payload.get("dedupe_action", "skip")
                    payload["dedupe"] = {"rule": "reminder", "score": known.score, "reminder_id": known.reminder_id}
        if prop.kind == "task":
            due = date.fromisoformat(payload["due_date"]) if payload.get("due_date") else None
            active = [
                ActiveTitle(r["id"], r["title"], date.fromisoformat(r["due_date"]) if r["due_date"] else None)
                for r in repo.list_tasks(db, status="active")
            ]
            match = find_duplicate(payload["title"], due, active)
            conflicts_update["dedupe_of_task_id"] = None if match is None else match.dedupe_of_task_id
            if match is None:
                payload.pop("dedupe", None)
                payload.pop("dedupe_action", None)
            else:
                payload["dedupe_action"] = payload.get("dedupe_action", "skip")
                payload["dedupe"] = {"rule": match.rule, "score": match.score, "task_id": match.dedupe_of_task_id}
    q["answered"], q["answer"] = True, value
    with write_tx(db):
        repo.update_row(db, "proposals", proposal_id, {"payload_json": _dump(payload), **conflicts_update})
    updated = proposals.get_proposal(db, proposal_id)
    assert updated is not None  # noqa: S101
    return updated
