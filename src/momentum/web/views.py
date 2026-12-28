"""Turn service results into plain dicts for templates. No HTML is built here: templates escape everything."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from momentum.db import repo
from momentum.services import calendar_import, capture, habits, proposals
from momentum.services.proposals import Proposal
from momentum.web import copy as web_copy

KIND_LABEL = {
    "task": "Task",
    "reminder": "Reminder",
    "goal": "Goal",
    "project": "Project",
    "time_block": "Time block",
    "context_update": "Context note",
    "capacity_change": "Lower the daily load",
    "defer": "Move to a later day",
    "shrink": "Make it smaller",
    "carry": "Carry to tomorrow",
    "drop": "Stop tracking",
    "split": "Split in two",
    "availability_change": "Availability window",
    "preference": "Planning preference",
}
SECTION_LABEL = {
    "identity": "Identity",
    "ambitions": "Ambitions",
    "values": "Values",
    "constraints": "Constraints",
    "routines": "Routines",
    "commitments": "Commitments",
    "energy": "Energy",
    "other": "Other",
}
KIND_OPTIONS = {
    "focus_high": "Deep focus",
    "focus_low": "Light focus",
    "work": "Work",
    "quiet": "Quiet",
    "unavailable": "Unavailable",
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# (field, label, input type); a field is sent as an edit only when the owner changed it.
EDITABLE: dict[str, list[tuple[str, str, str]]] = {
    "task": [
        ("title", "Title", "text"),
        ("next_action", "Next action", "text"),
        ("estimate_min", "Minutes", "number"),
        ("energy", "Energy", "energy"),
        ("due_date", "Due date", "date"),
        ("due_time", "Due time", "time"),
    ],
    "reminder": [("title", "Title", "text"), ("fire_local", "When", "datetime-local")],
    "goal": [
        ("statement", "Goal", "text"),
        ("why", "Why", "text"),
        ("target_date", "Target date", "date"),
        ("review_cadence", "Review", "cadence"),
    ],
    "project": [("title", "Title", "text"), ("outcome", "Outcome", "text"), ("done_definition", "Done means", "text")],
    "time_block": [
        ("title", "Title", "text"),
        ("start_local", "Start", "datetime-local"),
        ("end_local", "End", "datetime-local"),
    ],
    "context_update": [("section", "Section", "section"), ("text", "Text", "textarea")],
    "capacity_change": [
        ("cap_factor", "Load factor (0.2 to 1)", "float"),
        ("start_date", "From", "date"),
        ("end_date", "To", "date"),
    ],
    "defer": [("due_date", "New day", "date"), ("due_time", "New time", "time")],
    "shrink": [("mvv", "Smallest version", "text")],
}
_NULLABLE = {"energy", "due_date", "due_time", "target_date"}
_INT = {"estimate_min", "priority"}


@dataclass(frozen=True, slots=True)
class FieldView:
    name: str
    label: str
    kind: str
    value: str


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def edit_fields(p: Proposal) -> list[FieldView]:
    return [FieldView(n, label, kind, _s(p.payload.get(n))) for n, label, kind in EDITABLE.get(p.kind, [])]


def edits_from_form(p: Proposal, form: dict[str, str]) -> dict[str, Any]:
    """Only fields that differ from the stored value, typed for `proposals.accept(edits=...)`."""
    out: dict[str, Any] = {}
    for name, _label, kind in EDITABLE.get(p.kind, []):
        key = f"edit_{name}"
        if key not in form:
            continue
        raw = form[key].strip()
        if raw == _s(p.payload.get(name)):
            continue
        if raw == "" and p.payload.get(name) is None:
            continue
        if raw == "" and name in _NULLABLE:
            out[name] = None
        elif name in _INT:
            if not raw.lstrip("-").isdigit():
                raise ValueError(f"{label_of(p.kind, name)} must be a whole number")
            out[name] = int(raw)
        elif kind == "float":
            try:
                out[name] = float(raw)
            except ValueError:
                raise ValueError(f"{label_of(p.kind, name)} must be a number") from None
        else:
            out[name] = raw
    if form.get("edit_dedupe_action") == "create":
        out["dedupe_action"] = "create"
    return out


def label_of(kind: str, name: str) -> str:
    return next((label for n, label, _ in EDITABLE.get(kind, []) if n == name), name)


def _when_lines(p: dict[str, Any]) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []

    def pretty(value: str) -> str:
        return value.replace("T", " ")

    if p.get("fire_local"):
        lines.append(("When", pretty(p["fire_local"])))
    elif p.get("fire_date"):
        lines.append(("Day", p["fire_date"]))
    if p.get("start_local"):
        lines.append(("When", f"{pretty(p['start_local'])} to {_s(p.get('end_local'))[11:]}"))
    if p.get("due_date"):
        lines.append(("Due", p["due_date"] + (f" {p['due_time']}" if p.get("due_time") else "")))
    if p.get("when_local") and not p.get("due_date"):
        lines.append(("Planned for", pretty(p["when_local"])))
    if p.get("target_date"):
        lines.append(("Target date", p["target_date"]))
    if p.get("recurrence"):
        lines.append(("Repeats", habits.cadence(p["recurrence"])))
    if p.get("reason"):
        lines.append(("Why this slot", _s(p["reason"])))
    if p.get("dst_adjusted"):
        lines.append(("Note", "Moved past a clock change so it is not skipped."))
    return lines


def describe(db: sqlite3.Connection, p: Proposal) -> dict[str, Any]:
    """Everything a proposal card shows."""
    payload = p.payload
    title = (
        payload.get("title")
        or payload.get("statement")
        or (SECTION_LABEL.get(payload.get("section", ""), "Context") + " note" if p.kind == "context_update" else None)
        or KIND_LABEL.get(p.kind, p.kind)
    )
    facts: list[tuple[str, str]] = _when_lines(payload)
    if payload.get("next_action") and payload["next_action"] != title:
        facts.append(("First step", payload["next_action"]))
    if payload.get("estimate_min"):
        facts.append(("Estimate", f"{payload['estimate_min']} min"))
    if p.kind == "context_update":
        facts.append(("Add to", SECTION_LABEL.get(payload.get("section", ""), _s(payload.get("section")))))
        facts.append(("Text", _s(payload.get("text"))))
    for key, label in (
        ("mvv", "Smallest version"),
        ("outcome", "Outcome"),
        ("done_definition", "Done means"),
        ("why", "Why"),
    ):
        if payload.get(key):
            facts.append((label, str(payload[key])))
    if p.kind == "capacity_change":
        facts.append(
            (
                "Load factor",
                f"{payload.get('cap_factor')} from {payload.get('start_date')} to {payload.get('end_date')}",
            )
        )
    if p.kind == "split":
        facts.append(("Steps", " then ".join(payload.get("next_actions", []))))
    flags: list[str] = []
    if proposals.is_duplicate(p):
        other = repo.get_task(db, p.dedupe_of_task_id) if p.dedupe_of_task_id is not None else None
        label = f" ({other['title']})" if other is not None else ""
        flags.append(f"{web_copy.COPY['duplicate']}{label} It is skipped unless you choose to create it.")
    for conflict in p.conflicts:
        flags.append(_s(conflict.get("detail")) or _s(conflict.get("kind")))
    if p.capture_id is not None:
        cap = repo.get_capture(db, p.capture_id)
        if cap is not None and cap["is_paste"]:
            flags.append(web_copy.COPY["paste_flag"])
    if payload.get("capture_flagged"):
        flags.append(web_copy.COPY["flagged"])
    if p.origin == "decompose" or payload.get("suggested"):
        flags.append(web_copy.COPY["suggested"])
    questions = []
    for q in payload.get("questions", []):
        if q.get("answered"):
            continue
        chips = q.get("chips") or (capture.pod_chips(context_prefs(db)) if q.get("kind") == "part_of_day" else [])
        questions.append(
            {
                "id": q["id"],
                "text": q["question"],
                "blocking": bool(q.get("blocking")),
                "chips": [c["label"] for c in chips],
            }
        )
    return {
        "id": p.id,
        "batch_id": p.batch_id,
        "kind": p.kind,
        "kind_label": KIND_LABEL.get(p.kind, p.kind),
        "title": title,
        "facts": facts,
        "quote": p.source_quote,
        "flags": flags,
        "suggested": p.origin == "decompose" or bool(payload.get("suggested")),
        "questions": questions,
        "blocked": any(q["blocking"] for q in questions),
        "dedupe": proposals.is_duplicate(p),
        "fields": edit_fields(p),
        "status": p.status,
    }


def context_prefs(db: sqlite3.Connection) -> Any:
    from momentum.services import context

    return context.get_prefs(db)


def cards(db: sqlite3.Connection, props: list[Proposal]) -> list[dict[str, Any]]:
    return [describe(db, p) for p in props]


def batch_view(db: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    """Open cards of one batch plus the accept-all state (reason shown in plain words)."""
    open_ = proposals.list_proposals(db, batch_id=batch_id, status="proposed")
    state = proposals.accept_all_state(db, batch_id)
    return {
        "batch_id": batch_id,
        "cards": cards(db, open_),
        "accept_all": state.allowed,
        "reasons": list(state.reasons),
    }


def open_batches(db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every batch with open proposals, newest first."""
    seen: list[str] = []
    for p in sorted(proposals.list_proposals(db, status="proposed"), key=lambda x: -x.created_utc):
        if calendar_import.is_import(p):  # an import preview lives on its own page
            continue
        if p.batch_id not in seen:
            seen.append(p.batch_id)
    return [batch_view(db, b) for b in seen]


# ------------------------------------------------------------------ small formatters


def hhmm(local: str) -> str:
    return local[11:16] if len(local) >= 16 else local


def mask_url(url: str | None) -> str:
    """`https://l***:8443`: scheme and port stay, the host is hidden, the path is shown only if it is `/v1`."""
    if not url:
        return "not set"
    parts = urlsplit(url)
    host = parts.hostname or ""
    shown = (host[:1] + "***") if host else "***"
    port = f":{parts.port}" if parts.port else ""
    path = parts.path.rstrip("/") if re.fullmatch(r"/v1/?", parts.path or "") else ""
    return f"{parts.scheme or 'http'}://{shown}{port}{path}"


def mask_text(text: str, url: str | None) -> str:
    """Hide the endpoint's host wherever it appears in free text (error messages)."""
    if url:
        host = urlsplit(url).hostname
        if host:
            text = text.replace(host, host[:1] + "***")
    return text
