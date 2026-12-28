"""Standing context, settings, availability and the `context_intake` capture.

Context sections have a version counter on the row and a short history kept in `settings`
(`context_history:<section>`). Saving scans the text for secrets (keys, passwords, PINs, card numbers) and refuses
without echoing the match. Direct edits by the owner are audited as actor `user`; accepted `context_update`
proposals are audited as `user_confirmed_proposal` (see `proposals`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM, Prefs
from momentum.llm import injection
from momentum.planner import preferences as planner_preferences
from momentum.planner import structure
from momentum.planner.replan import PREFERENCES_KEY
from momentum.timeutil.whenspec import DEFAULT_PART_OF_DAY
from momentum.timeutil.zones import InvalidZoneError, validate_zone

if TYPE_CHECKING:
    from momentum.services.capture import CaptureOutcome

__all__ = [
    "AVAILABILITY_KINDS",
    "DEFAULT_WINDOWS_LABEL",
    "MAX_BODY",
    "PREFERENCES_KEY",
    "SECTIONS",
    "STRUCTURE_COOLDOWN_S",
    "SecretFound",
    "Section",
    "StructureResult",
    "apply_update",
    "clear_planning_preference",
    "context_intake",
    "default_window_rows",
    "delete_section",
    "describe_preferences",
    "get_availability",
    "get_current_tz",
    "get_history",
    "get_planning_preferences",
    "get_prefs",
    "get_sections",
    "get_settings",
    "propose_structure",
    "restore_version",
    "save_section",
    "set_availability",
    "set_current_tz",
    "set_load_cap",
    "set_nudge_budget",
    "set_part_of_day",
    "set_quiet_hours",
    "use_default_windows",
    "write_structured",
]

SECTIONS = ("identity", "ambitions", "values", "constraints", "routines", "commitments", "energy", "other")
AVAILABILITY_KINDS = ("work", "focus_high", "focus_low", "quiet", "unavailable")
MAX_BODY = 8000
HISTORY_LIMIT = 20
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


class SecretFound(ValueError):
    """The text looks like a secret. `rules` are rule ids only; the matched text is never kept."""

    def __init__(self, rules: tuple[str, ...]) -> None:
        super().__init__("That looks like a secret (a password, key, code or number), so it was not saved.")
        self.rules = rules


@dataclass(frozen=True, slots=True)
class Section:
    section: str
    body: str
    version: int
    updated_utc: int


def _check_section(section: str) -> None:
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}; expected one of {', '.join(SECTIONS)}")


def _history_key(section: str) -> str:
    return f"context_history:{section}"


def _check_body(body: str) -> None:
    if len(body) > MAX_BODY:
        raise ValueError(f"A context section is limited to 8,000 characters (this one has {len(body)}).")
    rules = injection.find_secrets(body)
    if rules:
        raise SecretFound(tuple(rules))


def _push_history(db: sqlite3.Connection, section: str, now_s: int) -> None:
    row = repo.get_context_section(db, section)
    if row is None:
        return
    history = list(repo.get_setting(db, _history_key(section), []))
    history.append({"version": row["version"], "body": row["body"], "updated_utc": row["updated_utc"]})
    repo.set_setting(db, _history_key(section), history[-HISTORY_LIMIT:], now_s)


def _save(
    db: sqlite3.Connection,
    section: str,
    body: str,
    now_s: int,
    *,
    actor: str,
    proposal_id: int | None,
) -> int:
    """Create or replace a section inside the caller's transaction. Returns the new version."""
    _check_section(section)
    _check_body(body)
    if not body.strip():
        raise ValueError("A context section cannot be empty; delete it instead.")
    existing = repo.get_context_section(db, section)
    _push_history(db, section, now_s)
    repo.set_context_section(db, section, body, now_s)
    row = repo.get_context_section(db, section)
    assert row is not None  # noqa: S101 - just written
    repo.write_audit(
        db,
        now_s,
        table_name="context_sections",
        row_id=row["id"],
        action="update" if existing is not None else "insert",
        actor=actor,  # type: ignore[arg-type]
        proposal_id=proposal_id,
        diff={"section": section, "version": row["version"], "chars": len(body)},
    )
    return int(row["version"])


def save_section(db: sqlite3.Connection, section: str, body: str, *, now: datetime) -> Section:
    """Owner edit of a section (versioned, 8,000-character cap, secret scan)."""
    now_s = int(now.timestamp())
    with write_tx(db):
        _save(db, section, body, now_s, actor="user", proposal_id=None)
    row = repo.get_context_section(db, section)
    assert row is not None  # noqa: S101
    return Section(row["section"], row["body"], row["version"], row["updated_utc"])


def apply_update(db: sqlite3.Connection, section: str, text: str, now_s: int, *, proposal_id: int) -> int:
    """Append an accepted `context_update` to its section (caller owns the transaction)."""
    existing = repo.get_context_section(db, section)
    body = text if existing is None else f"{existing['body']}\n{text}"
    return _save(db, section, body, now_s, actor="user_confirmed_proposal", proposal_id=proposal_id)


def get_sections(db: sqlite3.Connection) -> list[Section]:
    rows = sorted(repo.list_rows(db, "context_sections"), key=lambda r: SECTIONS.index(r["section"]))
    return [Section(r["section"], r["body"], r["version"], r["updated_utc"]) for r in rows]


def get_history(db: sqlite3.Connection, section: str) -> list[dict[str, Any]]:
    """Earlier versions of a section, oldest first (the current one is in `get_sections`)."""
    _check_section(section)
    return [dict(h) for h in repo.get_setting(db, _history_key(section), [])]


def restore_version(db: sqlite3.Connection, section: str, version: int, *, now: datetime) -> Section:
    """Make an earlier version current again (as a new version)."""
    for entry in get_history(db, section):
        if entry["version"] == version:
            return save_section(db, section, str(entry["body"]), now=now)
    raise LookupError(f"no version {version} in the history of {section!r}")


def delete_section(db: sqlite3.Connection, section: str, *, now: datetime) -> None:
    _check_section(section)
    now_s = int(now.timestamp())
    row = repo.get_context_section(db, section)
    if row is None:
        raise LookupError(f"no section {section!r}")
    with write_tx(db):
        _push_history(db, section, now_s)
        db.execute("DELETE FROM context_sections WHERE id=?", (row["id"],))
        repo.write_audit(
            db,
            now_s,
            table_name="context_sections",
            row_id=row["id"],
            action="delete",
            actor="user",
            diff={"section": section},
        )


# --------------------------------------------------------------------------- settings


def get_settings(db: sqlite3.Connection) -> Settings:
    """Built-in defaults overlaid with the owner's choices stored in the database."""
    return effective_settings(db, Settings())


def effective_settings(db: sqlite3.Connection, base: Settings) -> Settings:
    """`base` (the built-in defaults, or config.toml for the daemon) with the owner's saved choices on top.

    The one place that decides what the quiet hours, caps and budget are, for the web pages and the daemon alike.
    """
    return replace(
        base,
        nudge_budget=int(repo.get_setting(db, "nudge_budget", base.nudge_budget)),
        quiet_start=str(repo.get_setting(db, "quiet_start", base.quiet_start)),
        quiet_end=str(repo.get_setting(db, "quiet_end", base.quiet_end)),
        load_cap_min=int(repo.get_setting(db, "load_cap_min", base.load_cap_min)),
        buffer_default=float(repo.get_setting(db, "buffer_default", base.buffer_default)),
    )


def _put(db: sqlite3.Connection, now: datetime, **values: Any) -> None:
    now_s = int(now.timestamp())
    with write_tx(db):
        for key, value in values.items():
            repo.set_setting(db, key, value, now_s)


def set_quiet_hours(db: sqlite3.Connection, start: str, end: str, *, now: datetime) -> None:
    if not (_HHMM.fullmatch(start) and _HHMM.fullmatch(end)):
        raise ValueError("quiet hours must look like HH:MM (24 hour)")
    _put(db, now, quiet_start=start, quiet_end=end)


def set_load_cap(db: sqlite3.Connection, minutes: int, *, now: datetime) -> None:
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 30 <= minutes <= 1440:
        raise ValueError("load cap must be between 30 and 1440 minutes per day")
    _put(db, now, load_cap_min=minutes)


def set_nudge_budget(db: sqlite3.Connection, budget: int, *, now: datetime) -> None:
    if isinstance(budget, bool) or not isinstance(budget, int) or not 0 <= budget <= 100:
        raise ValueError("nudge budget must be between 0 and 100 per day")
    _put(db, now, nudge_budget=budget)


def get_prefs(db: sqlite3.Connection) -> Prefs:
    stored = repo.get_setting(db, "part_of_day", {})
    return Prefs(part_of_day_times={**DEFAULT_PART_OF_DAY, **stored})


def set_part_of_day(db: sqlite3.Connection, mapping: dict[str, str], *, now: datetime) -> None:
    for name, value in mapping.items():
        if name not in DEFAULT_PART_OF_DAY:
            raise ValueError(f"unknown part of day {name!r}")
        if not _HHMM.fullmatch(value):
            raise ValueError(f"part of day time must look like HH:MM, got {value!r}")
    current = dict(repo.get_setting(db, "part_of_day", {}))
    current.update(mapping)
    _put(db, now, part_of_day=current)


def get_current_tz(db: sqlite3.Connection, default: str) -> str:
    return str(repo.get_setting(db, "current_tz") or default)


def set_current_tz(db: sqlite3.Connection, tz: str, *, now: datetime) -> None:
    try:
        validate_zone(tz)
    except InvalidZoneError as exc:
        raise ValueError(str(exc)) from exc
    _put(db, now, current_tz=tz)


# --------------------------------------------------------------------------- availability


def get_availability(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return repo.list_availability(db)


DEFAULT_WINDOWS: tuple[tuple[str, str], ...] = (("09:00", "12:00"), ("13:00", "17:00"))
DEFAULT_WINDOWS_LABEL = "Monday to Friday, 09:00 to 12:00 and 13:00 to 17:00"
"""Working hours assumed when the owner has set none. Shown as defaults wherever they are used; editable on Context."""


def default_window_rows() -> list[dict[str, Any]]:
    return [
        {"weekday": day, "start": start, "end": end, "kind": "work"}
        for day in range(5)
        for start, end in DEFAULT_WINDOWS
    ]


def use_default_windows(db: sqlite3.Connection, *, now: datetime) -> None:
    """Save the default working hours as the owner's own windows (so they can edit or remove them one by one)."""
    if not repo.list_availability(db):
        set_availability(db, default_window_rows(), now=now)


def _check_window(window: dict[str, Any]) -> dict[str, Any]:
    weekday, start, end, kind = window.get("weekday"), window.get("start"), window.get("end"), window.get("kind")
    tz = window.get("tz")
    bad = (
        isinstance(weekday, bool)
        or not isinstance(weekday, int)
        or not 0 <= weekday <= 6
        or not isinstance(start, str)
        or not isinstance(end, str)
        or not _HHMM.fullmatch(start)
        or not _HHMM.fullmatch(end)
        or kind not in AVAILABILITY_KINDS
        or not (end > start or (end == "00:00" and start != "00:00"))
    )
    if not bad and tz is not None:
        try:
            validate_zone(str(tz))
        except InvalidZoneError:
            bad = True
    if bad:
        raise ValueError(f"bad availability window: {window!r}")
    return {"weekday": weekday, "start_local": start, "end_local": end, "kind": kind, "tz": tz}


def set_availability(db: sqlite3.Connection, windows: list[dict[str, Any]], *, now: datetime) -> None:
    """Replace the whole availability grid (all windows are validated first, so a bad one changes nothing)."""
    rows = [_check_window(w) for w in windows]
    with write_tx(db):
        db.execute("DELETE FROM availability")
        for row in rows:
            repo.insert_availability(db, **row)


# --------------------------------------------------------------------------- context intake


def context_intake(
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
    """A `context_intake` capture: the model proposes `context_update`s; nothing is saved until accepted."""
    from momentum.services import capture

    return capture.run_context_capture(db, text, source, tz, now, llm, reasoning=reasoning, region=region)


# --------------------------------------------------------------------------- structured preferences (P13)

STRUCTURE_COOLDOWN_S = 14 * 24 * 3600
"""A suggestion that was decided (accepted, rejected or expired) is not made again for 14 days (a design choice)."""
_STRUCTURE_KINDS = ("availability_change", "preference")
CLEARABLE = (*planner_preferences.LIMIT_KEYS, "buffer_default")


@dataclass(frozen=True, slots=True)
class StructureResult:
    status: str
    """`created`, or `nothing` (nothing found, or everything found was left out; see `skipped`)."""
    batch_id: str | None = None
    created: int = 0
    proposal_ids: tuple[int, ...] = ()
    skipped: tuple[str, ...] = ()
    """Why candidates were left out: `already_applied`, `open`, `recently_decided`."""


def get_planning_preferences(db: sqlite3.Connection) -> dict[str, Any]:
    """The accepted time limits, exactly as the planner reads them (garbage values are dropped)."""
    stored = repo.get_setting(db, PREFERENCES_KEY, {})
    if not isinstance(stored, dict):
        return {}
    return {
        k: v for k, v in stored.items() if k in planner_preferences.LIMIT_KEYS and planner_preferences.valid_limit(v)
    }


def describe_preferences(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """(key, plain text) of every accepted preference, for the Context and Settings pages."""
    out = [(k, f"No tasks {k.removeprefix('no_tasks_')} {v}") for k, v in sorted(get_planning_preferences(db).items())]
    buffer = repo.get_setting(db, "buffer_default")
    if isinstance(buffer, (int, float)) and not isinstance(buffer, bool) and 1.0 <= float(buffer) <= 2.0:
        out.append(("buffer_default", f"Planning buffer {float(buffer):g}"))
    return out


def clear_planning_preference(db: sqlite3.Connection, key: str, *, now: datetime) -> None:
    """Owner action: forget one accepted preference (the buffer goes back to the default)."""
    if key not in CLEARABLE:
        raise ValueError("That is not a planning preference.")
    now_s = int(now.timestamp())
    with write_tx(db):
        if key == "buffer_default":
            db.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            stored = dict(repo.get_setting(db, PREFERENCES_KEY, {}) or {})
            stored.pop(key, None)
            repo.set_setting(db, PREFERENCES_KEY, stored, now_s)
        repo.write_audit(db, now_s, table_name="settings", row_id=0, action="delete", actor="user", diff={"key": key})


def _is_applied(db: sqlite3.Connection, kind: str, payload: dict[str, Any]) -> bool:
    if kind == "preference":
        if payload["key"] == "buffer_default":
            return bool(repo.get_setting(db, "buffer_default") == payload["value"])
        return bool(get_planning_preferences(db).get(payload["key"]) == payload["value"])
    have = {(r["weekday"], r["start_local"], r["end_local"], r["kind"]) for r in repo.list_availability(db)}
    return all((d, payload["start"], payload["end"], payload["kind"]) in have for d in payload["weekdays"])


def propose_structure(db: sqlite3.Connection, *, now: datetime) -> StructureResult:
    """Scan the standing context for stated preferences and make PROPOSALS (origin `review`). Applies nothing.

    No model is involved: `planner.structure` is a closed grammar. Candidates already in place, already waiting, or
    decided in the last 14 days are left out, so asking twice never piles up cards.
    """
    from momentum.services import proposals

    now_s = int(now.timestamp())
    part_of_day = dict(get_prefs(db).part_of_day_times)
    open_effects: set[str] = set()
    recent_effects: set[str] = set()
    for row in repo.list_rows(db, "proposals", where={"origin": "review"}):
        if row["kind"] not in _STRUCTURE_KINDS:
            continue
        effect = json.loads(row["payload_json"]).get("effect")
        if row["status"] == "proposed":
            open_effects.add(str(effect))
        elif row["created_utc"] > now_s - STRUCTURE_COOLDOWN_S:
            recent_effects.add(str(effect))
    chosen: list[tuple[Section, structure.Candidate, str]] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for section in get_sections(db):
        for cand in structure.extract(section.body, part_of_day=part_of_day):
            effect = structure.dedupe_key(cand.kind, cand.payload)
            if effect in seen:
                continue
            seen.add(effect)
            if _is_applied(db, cand.kind, cand.payload):
                skipped.append("already_applied")
            elif effect in open_effects:
                skipped.append("open")
            elif effect in recent_effects:
                skipped.append("recently_decided")
            else:
                chosen.append((section, cand, effect))
    chosen = chosen[: structure.MAX_CANDIDATES]
    kept = tuple(sorted(set(skipped)))
    if not chosen:
        return StructureResult("nothing", skipped=kept)
    batch = proposals.new_batch_id()
    ids: list[int] = []
    with write_tx(db):
        for section, cand, effect in chosen:
            payload = {
                **cand.payload,
                "section": section.section,
                "context_version": section.version,
                "effect": effect,
                "questions": [],
            }
            ids.append(
                proposals.create_proposal(
                    db,
                    now_s,
                    batch_id=batch,
                    origin="review",
                    kind=cand.kind,
                    payload=payload,
                    source_quote=cand.quote,
                    span=cand.span,
                )
            )
    return StructureResult("created", batch, len(ids), tuple(ids), kept)


def write_structured(db: sqlite3.Connection, prop: Any, payload: dict[str, Any], now_s: int) -> dict[str, list[int]]:
    """Writer for an accepted `availability_change` or `preference` (called inside `proposals.accept`).

    Second line of defence: the quote must still be in the note, and every value must still trace to the quote.
    """
    from momentum.services import proposals

    row = repo.get_context_section(db, str(payload.get("section")))
    quote = prop.source_quote or ""
    if row is None or not quote or quote not in row["body"]:
        raise proposals.ProposalError("The note this came from has changed, so it was not applied.")
    if not structure.traces(payload, quote):
        raise proposals.ProposalError("These values do not match the note they came from, so nothing was applied.")
    if prop.kind == "availability_change":
        created: list[int] = []
        have = {(r["weekday"], r["start_local"], r["end_local"], r["kind"]) for r in repo.list_availability(db)}
        for day in payload["weekdays"]:
            window = _check_window(
                {"weekday": day, "start": payload["start"], "end": payload["end"], "kind": payload["kind"], "tz": None}
            )
            if (day, window["start_local"], window["end_local"], window["kind"]) in have:
                continue
            wid = repo.insert_availability(db, **window)
            created.append(wid)
            repo.write_audit(
                db,
                now_s,
                table_name="availability",
                row_id=wid,
                action="insert",
                actor="user_confirmed_proposal",
                proposal_id=prop.id,
                diff={"weekday": day, "start": payload["start"], "end": payload["end"], "kind": payload["kind"]},
            )
        return {"availability": created}
    key, value = payload["key"], payload["value"]
    if key in planner_preferences.LIMIT_KEYS and planner_preferences.valid_limit(value):
        stored = dict(repo.get_setting(db, PREFERENCES_KEY, {}) or {})
        stored[key] = value
        repo.set_setting(db, PREFERENCES_KEY, stored, now_s)
    elif key == "buffer_default" and isinstance(value, (int, float)) and 1.0 <= float(value) <= 2.0:
        repo.set_setting(db, "buffer_default", float(value), now_s)
    else:
        raise proposals.ProposalError("That preference is not one the planner uses.")
    repo.write_audit(
        db,
        now_s,
        table_name="settings",
        row_id=0,
        action="update",
        actor="user_confirmed_proposal",
        proposal_id=prop.id,
        diff={"key": key, "value": value},
    )
    return {}


QUIET_UNIFIED_KEY = "quiet_hours_unified"


def _quiet_minutes(start: str, end: str) -> int:
    s, e = int(start[:2]) * 60 + int(start[3:]), int(end[:2]) * 60 + int(end[3:])
    return (e - s) % 1440


def unify_quiet_hours(db: sqlite3.Connection, config: Settings, *, now: datetime) -> tuple[str, str] | None:
    """One-time migration to a single quiet-hours setting (the one saved in the app).

    Before, the web pages used the saved value and the reminder daemon used config.toml, so two values existed.
    The stricter (longer) of the saved value and an explicit config.toml value is kept, written to the saved
    setting. A config value equal to the built-in default counts as "not set". Runs once; returns the pair it wrote.
    """
    if repo.get_setting(db, QUIET_UNIFIED_KEY, False):
        return None
    default = Settings()
    saved_start, saved_end = repo.get_setting(db, "quiet_start"), repo.get_setting(db, "quiet_end")
    candidates: list[tuple[str, str]] = []
    if isinstance(saved_start, str) and isinstance(saved_end, str):
        candidates.append((saved_start, saved_end))
    if (config.quiet_start, config.quiet_end) != (default.quiet_start, default.quiet_end):
        candidates.append((config.quiet_start, config.quiet_end))
    chosen = max(candidates, key=lambda pair: _quiet_minutes(*pair), default=None)
    wrote = None
    if chosen is not None and chosen != (saved_start, saved_end):
        set_quiet_hours(db, chosen[0], chosen[1], now=now)
        wrote = chosen
    _put(db, now, **{QUIET_UNIFIED_KEY: True})
    return wrote
