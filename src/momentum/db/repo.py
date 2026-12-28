"""Plain-sqlite3 data helpers (no ORM). Callers own transactions (`connection.write_tx`).

Conventions:
- Every function takes the connection first. Times are passed in as epoch seconds (`now_utc`);
  nothing here reads a clock, so FakeClock-driven tests stay deterministic.
- Table and column names are validated against the real schema before they are put into SQL;
  values are always bound parameters.
- State changes that two processes may race on (claim, snooze, acknowledge, proposal decisions)
  are single conditional UPDATEs and return True only when exactly one row changed.
- The confirm-gate triggers still apply: inserting a row that cites an unconfirmed proposal raises
  `sqlite3.IntegrityError("unconfirmed proposal")`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

__all__ = [
    "acknowledge_instance",
    "add_task_dep",
    "add_task_event",
    "claim_instance",
    "decide_proposal",
    "delete_settings_older_than",
    "expire_stale_proposals",
    "get_row",
    "get_setting",
    "has_stale_open_proposals",
    "insert_row",
    "list_due_instances",
    "list_rows",
    "mark_block_slipped",
    "mark_delivered",
    "release_stale_claims",
    "set_instance_status",
    "set_setting",
    "snooze_instance",
    "update_row",
    "write_audit",
]

TABLES = frozenset(
    {
        "settings", "context_sections", "availability", "captures", "llm_calls", "proposals", "goals", "projects",
        "recurrences", "tasks", "task_deps", "time_blocks", "reminders", "reminder_instances", "notifications",
        "capacity_overrides", "reviews", "task_events", "audit_log", "balance_target", "balance_log", "balance_consent",
    }
)  # fmt: skip
INSTANCE_STATUSES = frozenset(
    {"pending", "claimed", "delivered", "acknowledged", "snoozed", "missed", "digested", "cancelled"}
)
STALE_CLAIM_SECONDS = 300

_columns_cache: dict[str, frozenset[str]] = {}


def _columns(conn: sqlite3.Connection, table: str) -> frozenset[str]:
    if table not in TABLES:
        raise ValueError(f"unknown table: {table!r}")
    cached = _columns_cache.get(table)
    if cached is None:
        cached = frozenset(row["name"] for row in conn.execute(f"PRAGMA table_info({table})"))
        _columns_cache[table] = cached
    return cached


def _check_columns(conn: sqlite3.Connection, table: str, names: Iterable[str]) -> None:
    known = _columns(conn, table)
    for name in names:
        if name not in known:
            raise ValueError(f"unknown column {name!r} for table {table!r}")


# --------------------------------------------------------------------------- generic helpers


def insert_row(conn: sqlite3.Connection, table: str, values: Mapping[str, Any], *, now_utc: int | None = None) -> int:
    """Insert one row and return its rowid. Fills created_utc/updated_utc from `now_utc` when absent."""
    known = _columns(conn, table)
    data = dict(values)
    if now_utc is not None:
        for stamp in ("created_utc", "updated_utc"):
            if stamp in known:
                data.setdefault(stamp, now_utc)
    _check_columns(conn, table, data)
    if not data:
        cur = conn.execute(f"INSERT INTO {table} DEFAULT VALUES")
    else:
        names = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        cur = conn.execute(f"INSERT INTO {table}({names}) VALUES ({marks})", tuple(data.values()))  # noqa: S608
    if cur.lastrowid is None:  # pragma: no cover - INSERT always sets it
        raise sqlite3.DatabaseError("insert returned no rowid")
    return cur.lastrowid


def get_row(conn: sqlite3.Connection, table: str, row_id: int) -> sqlite3.Row | None:
    _columns(conn, table)
    row: sqlite3.Row | None = conn.execute(f"SELECT * FROM {table} WHERE id=?", (row_id,)).fetchone()  # noqa: S608
    return row


def list_rows(
    conn: sqlite3.Connection,
    table: str,
    *,
    where: Mapping[str, Any] | None = None,
    order_by: str = "id",
    limit: int | None = None,
) -> list[sqlite3.Row]:
    """Rows matching equality filters (`None` matches NULL), ordered ascending by `order_by`."""
    conditions = dict(where or {})
    _check_columns(conn, table, [order_by, *conditions])
    clauses = [f"{name} IS ?" for name in conditions]
    sql = f"SELECT * FROM {table}"  # noqa: S608 - table and columns validated above
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += f" ORDER BY {order_by}"
    params: list[Any] = list(conditions.values())
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return list(conn.execute(sql, params).fetchall())


def update_row(
    conn: sqlite3.Connection, table: str, row_id: int, values: Mapping[str, Any], *, now_utc: int | None = None
) -> bool:
    """Update columns of one row; sets updated_utc when the table has it and `now_utc` is given."""
    known = _columns(conn, table)
    data = dict(values)
    _check_columns(conn, table, data)
    if not data:
        return False
    if now_utc is not None and "updated_utc" in known:
        data.setdefault("updated_utc", now_utc)
    assignments = ", ".join(f"{name}=?" for name in data)
    cur = conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*data.values(), row_id))  # noqa: S608
    return cur.rowcount == 1


# --------------------------------------------------------------------------- per-table wrappers


def insert_capture(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "captures", fields, now_utc=now_utc)


def get_capture(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "captures", row_id)


def list_captures(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "captures", where=where)


def insert_llm_call(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "llm_calls", fields, now_utc=now_utc)


def list_llm_calls(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "llm_calls", where=where)


def insert_proposal(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "proposals", fields, now_utc=now_utc)


def get_proposal(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "proposals", row_id)


def list_proposals(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "proposals", where=where)


def insert_goal(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "goals", fields, now_utc=now_utc)


def get_goal(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "goals", row_id)


def list_goals(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "goals", where=where)


def insert_project(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "projects", fields, now_utc=now_utc)


def get_project(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "projects", row_id)


def list_projects(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "projects", where=where)


def insert_recurrence(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "recurrences", fields, now_utc=now_utc)


def get_recurrence(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "recurrences", row_id)


def list_recurrences(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "recurrences", where=where)


def insert_task(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "tasks", fields, now_utc=now_utc)


def get_task(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "tasks", row_id)


def list_tasks(conn: sqlite3.Connection, *, limit: int | None = None, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "tasks", where=where, limit=limit)


def add_task_dep(conn: sqlite3.Connection, task_id: int, depends_on_id: int) -> None:
    conn.execute("INSERT INTO task_deps(task_id, depends_on_id) VALUES (?, ?)", (task_id, depends_on_id))


def insert_time_block(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "time_blocks", fields, now_utc=now_utc)


def get_time_block(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "time_blocks", row_id)


def list_time_blocks(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "time_blocks", where=where, order_by="start_utc")


def mark_block_slipped(conn: sqlite3.Connection, block_id: int, now_utc: int) -> bool:
    """committed -> slipped (status only; times are never touched). False when the block is not committed."""
    cur = conn.execute(
        "UPDATE time_blocks SET status='slipped', updated_utc=? WHERE id=? AND status='committed'",
        (now_utc, block_id),
    )
    return cur.rowcount == 1


def insert_reminder(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    """`class` is a Python keyword: pass it as `**{"class": "explicit"}`."""
    return insert_row(conn, "reminders", fields, now_utc=now_utc)


def get_reminder(conn: sqlite3.Connection, row_id: int) -> sqlite3.Row | None:
    return get_row(conn, "reminders", row_id)


def list_reminders(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "reminders", where=where)


def count_reminders(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT count(*) FROM reminders").fetchone()[0])


def insert_notification(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "notifications", fields, now_utc=now_utc)


def list_notifications(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "notifications", where=where)


def insert_capacity_override(conn: sqlite3.Connection, **fields: Any) -> int:
    return insert_row(conn, "capacity_overrides", fields)


def list_capacity_overrides(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "capacity_overrides", where=where)


def insert_review(conn: sqlite3.Connection, now_utc: int, **fields: Any) -> int:
    return insert_row(conn, "reviews", fields, now_utc=now_utc)


def list_reviews(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "reviews", where=where)


def insert_availability(conn: sqlite3.Connection, **fields: Any) -> int:
    return insert_row(conn, "availability", fields)


def list_availability(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "availability", where=where)


def list_audit_log(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "audit_log", where=where)


# --------------------------------------------------------------------------- settings and context


def set_setting(conn: sqlite3.Connection, key: str, value: Any, now_utc: int) -> None:
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_utc) VALUES (?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_utc=excluded.updated_utc",
        (key, json.dumps(value), now_utc),
    )


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    return default if row is None else json.loads(row["value_json"])


def delete_settings_older_than(conn: sqlite3.Connection, prefix: str, cutoff_utc: int) -> int:
    """Delete settings whose key starts with `prefix` and that were last written before `cutoff_utc`."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    cur = conn.execute(
        "DELETE FROM settings WHERE key LIKE ? ESCAPE '\\' AND updated_utc<?", (escaped + "%", cutoff_utc)
    )
    return cur.rowcount


def set_context_section(conn: sqlite3.Connection, section: str, body: str, now_utc: int) -> None:
    """Create or replace a context section, bumping its version."""
    conn.execute(
        "INSERT INTO context_sections(section, body, version, updated_utc) VALUES (?, ?, 1, ?)"
        " ON CONFLICT(section) DO UPDATE SET body=excluded.body, version=version+1, updated_utc=excluded.updated_utc",
        (section, body, now_utc),
    )


def get_context_section(conn: sqlite3.Connection, section: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute("SELECT * FROM context_sections WHERE section=?", (section,)).fetchone()
    return row


# --------------------------------------------------------------------------- proposals


def decide_proposal(
    conn: sqlite3.Connection,
    proposal_id: int,
    new_status: Literal["accepted", "edited", "rejected", "expired"],
    now_utc: int,
) -> bool:
    """Decide a still-open proposal. False when it was already decided (conditional update)."""
    if new_status not in ("accepted", "edited", "rejected", "expired"):
        raise ValueError(f"cannot decide a proposal with status {new_status!r}")
    cur = conn.execute(
        "UPDATE proposals SET status=?, decided_utc=? WHERE id=? AND status='proposed'",
        (new_status, now_utc, proposal_id),
    )
    return cur.rowcount == 1


def has_stale_open_proposals(conn: sqlite3.Connection, origin: str, cutoff_utc: int) -> bool:
    """A cheap read: is any open proposal of `origin` created at or before `cutoff_utc`?"""
    row = conn.execute(
        "SELECT 1 FROM proposals WHERE origin=? AND status='proposed' AND created_utc<=? LIMIT 1",
        (origin, cutoff_utc),
    ).fetchone()
    return row is not None


def expire_stale_proposals(conn: sqlite3.Connection, origin: str, cutoff_utc: int, now_utc: int) -> int:
    """Open proposals of `origin` created at or before `cutoff_utc` become `expired`. Returns how many.

    One conditional UPDATE: a proposal the person decided in the meantime is not touched. Nothing else is written.
    """
    cur = conn.execute(
        "UPDATE proposals SET status='expired', decided_utc=? WHERE origin=? AND status='proposed' AND created_utc<=?",
        (now_utc, origin, cutoff_utc),
    )
    return cur.rowcount


# --------------------------------------------------------------------------- reminder instances


def insert_instance_once(conn: sqlite3.Connection, **fields: Any) -> int | None:
    """Insert a reminder instance; None when (reminder_id, occurrence_key) already exists."""
    _check_columns(conn, "reminder_instances", fields)
    names = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    cur = conn.execute(
        f"INSERT OR IGNORE INTO reminder_instances({names}) VALUES ({marks})",  # noqa: S608 - columns validated
        tuple(fields.values()),
    )
    return cur.lastrowid if cur.rowcount == 1 else None


def get_instance(conn: sqlite3.Connection, instance_id: int) -> sqlite3.Row | None:
    return get_row(conn, "reminder_instances", instance_id)


def list_due_instances(
    conn: sqlite3.Connection, now_utc: int, statuses: Sequence[str] = ("pending",), limit: int | None = None
) -> list[sqlite3.Row]:
    """Instances in `statuses` with due_utc <= now, oldest first."""
    _check_statuses(statuses)
    marks = ", ".join("?" for _ in statuses)
    sql = f"SELECT * FROM reminder_instances WHERE status IN ({marks}) AND due_utc<=? ORDER BY due_utc, id"  # noqa: S608
    params: list[Any] = [*statuses, now_utc]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return list(conn.execute(sql, params).fetchall())


def _check_statuses(statuses: Iterable[str]) -> None:
    for status in statuses:
        if status not in INSTANCE_STATUSES:
            raise ValueError(f"unknown instance status: {status!r}")


def claim_instance(conn: sqlite3.Connection, instance_id: int, now_utc: int) -> bool:
    """pending -> claimed. Exactly one caller wins; the rest get False."""
    cur = conn.execute(
        "UPDATE reminder_instances SET status='claimed', claimed_utc=? WHERE id=? AND status='pending'",
        (now_utc, instance_id),
    )
    return cur.rowcount == 1


def mark_delivered(conn: sqlite3.Connection, instance_id: int, now_utc: int, late_by_s: int | None = None) -> bool:
    cur = conn.execute(
        "UPDATE reminder_instances SET status='delivered', delivered_utc=?, late_by_s=?"
        " WHERE id=? AND status='claimed'",
        (now_utc, late_by_s, instance_id),
    )
    return cur.rowcount == 1


def release_stale_claims(conn: sqlite3.Connection, now_utc: int, older_than_s: int = STALE_CLAIM_SECONDS) -> int:
    """Put instances claimed `older_than_s` seconds ago or more back to pending; returns how many."""
    cur = conn.execute(
        "UPDATE reminder_instances SET status='pending', claimed_utc=NULL WHERE status='claimed' AND claimed_utc<=?",
        (now_utc - older_than_s,),
    )
    return cur.rowcount


def acknowledge_instance(conn: sqlite3.Connection, instance_id: int, now_utc: int) -> bool:
    cur = conn.execute(
        "UPDATE reminder_instances SET status='acknowledged', ack_utc=?"
        " WHERE id=? AND status IN ('pending','claimed','delivered','snoozed')",
        (now_utc, instance_id),
    )
    return cur.rowcount == 1


def snooze_instance(conn: sqlite3.Connection, instance_id: int, *, due_utc: int, due_local: str) -> bool:
    """Move an open instance to a later time (back to pending) and count the snooze.

    False when it was already acknowledged, missed, digested or cancelled.
    """
    cur = conn.execute(
        "UPDATE reminder_instances SET status='pending', due_utc=?, due_local=?, snooze_count=snooze_count+1,"
        " claimed_utc=NULL, delivered_utc=NULL"
        " WHERE id=? AND status IN ('pending','claimed','delivered','snoozed')",
        (due_utc, due_local, instance_id),
    )
    return cur.rowcount == 1


def set_instance_status(
    conn: sqlite3.Connection, instance_id: int, new_status: str, *, from_statuses: Sequence[str]
) -> bool:
    """Conditional status change (for example pending -> missed or digested)."""
    _check_statuses([new_status, *from_statuses])
    marks = ", ".join("?" for _ in from_statuses)
    cur = conn.execute(
        f"UPDATE reminder_instances SET status=? WHERE id=? AND status IN ({marks})",  # noqa: S608 - statuses validated
        (new_status, instance_id, *from_statuses),
    )
    return cur.rowcount == 1


# --------------------------------------------------------------------------- events and audit


def add_task_event(
    conn: sqlite3.Connection,
    task_id: int,
    event: str,
    actor: Literal["user", "system"],
    now_utc: int,
    detail: Mapping[str, Any] | None = None,
) -> int:
    return insert_row(
        conn,
        "task_events",
        {
            "task_id": task_id,
            "event": event,
            "actor": actor,
            "detail_json": None if detail is None else json.dumps(detail),
            "created_utc": now_utc,
        },
    )


def list_task_events(conn: sqlite3.Connection, **where: Any) -> list[sqlite3.Row]:
    return list_rows(conn, "task_events", where=where)


def write_audit(
    conn: sqlite3.Connection,
    now_utc: int,
    *,
    table_name: str,
    row_id: int,
    action: Literal["insert", "update", "delete"],
    actor: Literal["user", "system", "user_confirmed_proposal"],
    proposal_id: int | None = None,
    diff: Mapping[str, Any] | None = None,
) -> int:
    return insert_row(
        conn,
        "audit_log",
        {
            "table_name": table_name,
            "row_id": row_id,
            "action": action,
            "actor": actor,
            "proposal_id": proposal_id,
            "diff_json": None if diff is None else json.dumps(diff),
            "created_utc": now_utc,
        },
    )
