"""Optional READ-ONLY import of a local .ics file (ADDENDUM-3 D9, phase P13).

The file is read from bytes the person chose; nothing is fetched and nothing is written back. `preview` turns it into
PROPOSALS (origin `schedule`, kind `time_block`, payload key `ics`) and writes nothing else. Only an accept creates,
updates or cancels a fixed block (`write_event`, called by `proposals.accept` inside its transaction), so the confirm
gate, the audit log and the restraint snapshot all apply as they do for any other proposal.

- Identity: the event UID (stored only as a hash) plus the occurrence, kept in a small index in `settings`. A second
  import of the same file makes nothing; a changed event becomes an `update` of the same block; an event the file now
  marks cancelled (or drops with EXDATE) becomes a `cancel`. A block the owner removed is not brought back.
- Blocks are `kind='fixed'` and pinned, so placement treats the time as unavailable (with its usual transition gap).
- Only a short label per event is kept (see `planner.ics`). Calendar text never goes into a model prompt: titles are
  sanitised labels and the descriptions are never read.
- Caps: file size, events, blocks per file (`planner.ics`), and the index below.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.planner import ics
from momentum.services import proposals
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "INDEX_KEY",
    "MAX_BODY",
    "MAX_BYTES",
    "MAX_INDEX",
    "ORIGIN",
    "REASON_TEXT",
    "ImportPreview",
    "ImportRefused",
    "discard",
    "imported_count",
    "is_import",
    "open_batch",
    "preview",
    "rows",
    "write_event",
]

ORIGIN = "schedule"
MAX_BYTES = ics.MAX_BYTES
MAX_BODY = MAX_BYTES + 256 * 1024
"""Largest upload body the web layer reads at all (the file plus form overhead)."""
INDEX_KEY = "calendar_index"
MAX_INDEX = 4000
KEEP_S = 30 * 24 * 3600
_LOCAL = "%Y-%m-%dT%H:%M"
REASON_TEXT = {
    "free": "is marked as free in the file",
    "no_end": "has no end time",
    "bad_range": "ends before it starts",
    "bad_date": "has a date that could not be read",
    "unknown_zone": "uses a time zone that is not known",
    "bad_rule": "has a repeat rule that is not supported",
    "too_many": "repeats too often to import",
    "too_long": "is longer than 31 days",
    "out_of_range": "has a date outside 1970 to 2100",
    "duplicate": "appears twice in the file",
    "over_cap": "were left out: one import reads at most 400 blocks in the next 8 weeks",
    "over_cap_events": "were left out: one import reads at most 1,000 events from a file",
    "no_uid": "has no ID, so it cannot be told apart from others",
    "cancelled": "was cancelled and was never imported",
}
FLAG_TEXT = {"instruction_like": "The title looked like instructions to an assistant, so it was replaced."}


class ImportRefused(ValueError):
    """The whole file is refused; the message is plain text safe to show."""


@dataclass(slots=True)
class ImportPreview:
    batch_id: str | None = None
    proposal_ids: list[int] = field(default_factory=list)
    created: int = 0
    updated: int = 0
    cancelled: int = 0
    unchanged: int = 0
    skipped: list[ics.Skipped] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- the index


def _uid_hash(uid: str) -> str:
    return hashlib.sha256(uid.encode("utf-8", "replace")).hexdigest()[:16]


def _fingerprint(ev: ics.IcsEvent) -> str:
    text = f"{int(ev.start_utc.timestamp())}|{int(ev.end_utc.timestamp())}|{ev.title}|{int(ev.all_day)}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _load_index(db: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    stored = repo.get_setting(db, INDEX_KEY, {})
    events = stored.get("events") if isinstance(stored, dict) else None
    return events if isinstance(events, dict) else {}


def _save_index(db: sqlite3.Connection, index: dict[str, dict[str, Any]], now_s: int) -> None:
    kept = {k: v for k, v in index.items() if int(v.get("e", 0)) >= now_s - KEEP_S}
    repo.set_setting(db, INDEX_KEY, {"v": 1, "events": kept}, now_s)


# --------------------------------------------------------------------------- preview


def _payload(
    ev: ics.IcsEvent, tz: str, action: str, key: str, uid_hash: str, overlaps: int, **extra: Any
) -> dict[str, Any]:
    start, end = int(ev.start_utc.timestamp()), int(ev.end_utc.timestamp())
    return {
        "title": ev.title,
        "kind": "fixed",
        "time_mode": "floating" if ev.floating else "fixed_zone",
        "tz": tz,
        "start_utc": start,
        "end_utc": end,
        "start_local": utc_to_local(ev.start_utc, tz).strftime(_LOCAL),
        "end_local": utc_to_local(ev.end_utc, tz).strftime(_LOCAL),
        "minutes": (end - start) // 60,
        "pinned": 1,
        "questions": [],
        "ics": {
            "action": action,
            "key": key,
            "fp": _fingerprint(ev),
            "uid_hash": uid_hash,
            "occ": ev.occ_key,
            "overlaps": overlaps,
            "all_day": ev.all_day,
            "flags": list(ev.flags),
            **extra,
        },
    }


def preview(db: sqlite3.Connection, raw: bytes, *, now: datetime, tz: str) -> ImportPreview:
    """Parse `raw` and write a PREVIEW (proposals only). Nothing is created until the proposals are accepted."""
    try:
        parsed = ics.parse_bytes(raw, now=now, tz=tz)
    except ics.IcsError as exc:
        raise ImportRefused(str(exc)) from exc
    index = _load_index(db)
    out = ImportPreview(skipped=list(parsed.skipped), notes=list(parsed.notes))
    committed = repo.list_time_blocks(db, status="committed")
    planned: list[tuple[str, int | None, dict[str, Any]]] = []
    # past the cap only the cancellations of blocks we made count (bounded by the index, whatever the file holds)
    late = [e for e in parsed.late_cancelled if f"{_uid_hash(e.uid)}|{e.occ_key}" in index]
    for ev in [*parsed.events, *late]:
        uid_hash = _uid_hash(ev.uid)
        key = f"{uid_hash}|{ev.occ_key}"
        entry = index.get(key)
        block = repo.get_time_block(db, int(entry["b"])) if entry else None
        start_s, end_s = int(ev.start_utc.timestamp()), int(ev.end_utc.timestamp())
        overlaps = sum(1 for b in committed if b["start_utc"] < end_s and start_s < b["end_utc"])
        if ev.cancelled:
            if entry is None:
                out.skipped.append(ics.Skipped(ev.title, "cancelled"))
            elif block is None or block["status"] != "committed":
                out.unchanged += 1
            else:
                shown = ics.IcsEvent(
                    ev.uid,
                    ev.occ_key,
                    block["title"],
                    ev.start_utc,
                    ev.end_utc,
                    ev.all_day,
                    ev.floating,
                    True,
                    ev.flags,
                )
                planned.append(("cancel", block["id"], _payload(shown, tz, "cancel", key, uid_hash, 0)))
            continue
        if entry is None:
            planned.append(("create", None, _payload(ev, tz, "create", key, uid_hash, overlaps)))
        elif block is None or block["status"] != "committed" or entry.get("f") == _fingerprint(ev):
            out.unchanged += 1
        else:
            planned.append(("update", block["id"], _payload(ev, tz, "update", key, uid_hash, overlaps)))
    present: dict[str, set[str]] = {}
    for uid, occ_key in parsed.seen_keys:  # not `events`: a block left out by the cap was not removed from the file
        present.setdefault(_uid_hash(uid), set()).add(f"{_uid_hash(uid)}|{occ_key}")
    now_s = int(now.timestamp())
    window_end = now_s + ics.WINDOW_DAYS * 86400
    for key, entry in index.items():
        uid_hash = key.split("|", 1)[0]
        if uid_hash not in present or key in present[uid_hash]:
            continue  # the event is not in this file at all (a partial export), or this occurrence is still there
        block = repo.get_time_block(db, int(entry["b"]))
        if block is None or block["status"] != "committed":
            continue
        if block["end_utc"] <= now_s or block["start_utc"] >= window_end:
            continue
        shown = ics.IcsEvent(
            "",
            key.split("|", 1)[1],
            block["title"],
            datetime.fromtimestamp(block["start_utc"], UTC),
            datetime.fromtimestamp(block["end_utc"], UTC),
            False,
            block["time_mode"] == "floating",
            True,
            (),
        )
        planned.append(("cancel", block["id"], _payload(shown, tz, "cancel", key, uid_hash, 0)))
    if len(index) + sum(1 for a, _, _ in planned if a == "create") > MAX_INDEX:
        raise ImportRefused("Too many imported events are already stored. Remove old calendar blocks first.")
    out.created = sum(1 for a, _, _ in planned if a == "create")
    out.updated = sum(1 for a, _, _ in planned if a == "update")
    out.cancelled = sum(1 for a, _, _ in planned if a == "cancel")
    if not planned:
        return out
    batch = proposals.new_batch_id()
    with write_tx(db):
        for row in _open_import_rows(db):
            repo.decide_proposal(db, row["id"], "expired", now_s)
        for _action, target, payload in planned:
            out.proposal_ids.append(
                proposals.create_proposal(
                    db, now_s, batch_id=batch, origin=ORIGIN, kind="time_block", payload=payload, target_id=target
                )
            )
    out.batch_id = batch
    return out


# --------------------------------------------------------------------------- reading previews


def is_import(p: proposals.Proposal) -> bool:
    return p.kind == "time_block" and isinstance(p.payload.get("ics"), dict)


def _open_import_rows(db: sqlite3.Connection) -> list[sqlite3.Row]:
    found = []
    for row in db.execute(
        "SELECT * FROM proposals WHERE origin=? AND kind='time_block' AND status='proposed'", (ORIGIN,)
    ):
        try:
            if isinstance(json.loads(row["payload_json"]).get("ics"), dict):
                found.append(row)
        except ValueError:
            continue
    return found


def open_batch(db: sqlite3.Connection) -> str | None:
    """The batch id of the preview waiting for a decision, if any."""
    found = _open_import_rows(db)
    return str(found[-1]["batch_id"]) if found else None


def rows(db: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    """The preview as plain dicts for the page (text is escaped by the template)."""
    out: list[dict[str, Any]] = []
    for p in proposals.list_proposals(db, batch_id=batch_id, status="proposed"):
        if not is_import(p):
            continue
        info = p.payload["ics"]
        out.append(
            {
                "id": p.id,
                "action": info["action"],
                "title": p.payload["title"],
                "when": f"{p.payload['start_local'].replace('T', ' ')} to {p.payload['end_local'][11:]}"
                if not info.get("all_day")
                else f"{p.payload['start_local'][:10]} (all day)",
                "all_day": bool(info.get("all_day")),
                "overlaps": int(info.get("overlaps", 0)),
                "notes": [FLAG_TEXT[f] for f in info.get("flags", []) if f in FLAG_TEXT],
            }
        )
    return out


def discard(db: sqlite3.Connection, batch_id: str, *, now: datetime) -> int:
    """Reject every open proposal of an import batch. Writes nothing else."""
    now_s = int(now.timestamp())
    count = 0
    with write_tx(db):
        for p in proposals.list_proposals(db, batch_id=batch_id, status="proposed"):
            if is_import(p) and repo.decide_proposal(db, p.id, "rejected", now_s):
                count += 1
    return count


def imported_count(db: sqlite3.Connection) -> int:
    """Imported events that still have a committed block."""
    total = 0
    for entry in _load_index(db).values():
        block = repo.get_time_block(db, int(entry.get("b", 0)))
        if block is not None and block["status"] == "committed":
            total += 1
    return total


# --------------------------------------------------------------------------- the writer (inside accept's transaction)


def write_event(
    db: sqlite3.Connection, prop: proposals.Proposal, p: dict[str, Any], now_s: int
) -> dict[str, list[int]]:
    info = p["ics"]
    action = info.get("action")
    index = _load_index(db)
    key = str(info["key"])
    if action == "create":
        start, end = int(p["start_utc"]), int(p["end_utc"])
        if not (start < end and p.get("time_mode") in ("floating", "fixed_zone") and len(str(p["title"])) <= 200):
            raise proposals.ProposalError("This calendar event is not valid, so it was not added.")
        bid = repo.insert_time_block(
            db,
            now_s,
            task_id=None,
            title=str(p["title"]),
            start_local=p["start_local"],
            end_local=p["end_local"],
            tz=p["tz"],
            time_mode=p["time_mode"],
            start_utc=start,
            end_utc=end,
            kind="fixed",
            pinned=1,
            status="committed",
            origin_proposal_id=prop.id,
        )
        _audit(db, now_s, bid, "insert", prop.id, {"title": p["title"], "start_utc": start, "imported": True})
        index[key] = {"b": bid, "f": info["fp"], "e": end}
        _save_index(db, index, now_s)
        return {"time_blocks": [bid]}
    block = None if prop.target_id is None else repo.get_time_block(db, prop.target_id)
    if block is None or block["status"] != "committed":
        raise proposals.ProposalError("That event was removed from your plan, so it was not changed.")
    if action == "update":
        values = {
            "title": str(p["title"]),
            "start_local": p["start_local"],
            "end_local": p["end_local"],
            "tz": p["tz"],
            "time_mode": p["time_mode"],
            "start_utc": int(p["start_utc"]),
            "end_utc": int(p["end_utc"]),
        }
        if values["start_utc"] >= values["end_utc"]:
            raise proposals.ProposalError("This calendar event is not valid, so it was not changed.")
        repo.update_row(db, "time_blocks", block["id"], values, now_utc=now_s)
        _audit(db, now_s, block["id"], "update", prop.id, {"title": values["title"], "start_utc": values["start_utc"]})
        index[key] = {"b": block["id"], "f": info["fp"], "e": values["end_utc"]}
    elif action == "cancel":
        db.execute("UPDATE time_blocks SET status='cancelled', updated_utc=? WHERE id=?", (now_s, block["id"]))
        _audit(db, now_s, block["id"], "update", prop.id, {"status": "cancelled", "imported": True})
        index[key] = {"b": block["id"], "f": info["fp"], "e": int(block["end_utc"])}
    else:
        raise proposals.ProposalError("This calendar proposal has no known action.")
    _save_index(db, index, now_s)
    return {}


def _audit(db: sqlite3.Connection, now_s: int, block_id: int, action: str, prop_id: int, diff: dict[str, Any]) -> None:
    repo.write_audit(
        db,
        now_s,
        table_name="time_blocks",
        row_id=block_id,
        action=action,  # type: ignore[arg-type]
        actor="user_confirmed_proposal",
        proposal_id=prop_id,
        diff=diff,
    )
