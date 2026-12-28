"""Export and import: a JSON round trip of every table (original capture text kept) and a Markdown export.

Files are written mode 0600 (inside a 0700 folder when this module creates it), never through a symlink, with a
header saying the file holds personal data. Import validates the file before touching the database, refuses a file
from a newer schema, and runs in one transaction: anything wrong rolls back and the database is unchanged. The
confirm-gate triggers still apply to imported rows.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from momentum.db import migrate, repo
from momentum.db.connection import write_tx
from momentum.services.context import QUIET_UNIFIED_KEY

__all__ = [
    "FORMAT",
    "HEADER",
    "ExportError",
    "ImportRefused",
    "export_data",
    "import_data",
    "read_export",
    "write_json_export",
    "write_markdown_export",
]

FORMAT = "momentum-export"
HEADER = (
    "This file holds personal data from Momentum: your notes exactly as you wrote them, goals, tasks, "
    "reminders and context. Keep it private; do not share or upload it."
)
TABLE_ORDER = (
    "settings",
    "context_sections",
    "availability",
    "captures",
    "llm_calls",
    "proposals",
    "goals",
    "projects",
    "recurrences",
    "tasks",
    "task_deps",
    "time_blocks",
    "reminders",
    "reminder_instances",
    "notifications",
    "capacity_overrides",
    "reviews",
    "task_events",
    "audit_log",
    "balance_target",
    "balance_log",
    "balance_consent",
)
_ORDER_BY = {"settings": "key", "task_deps": "task_id, depends_on_id"}
MAX_FILE_BYTES = 256 * 1024 * 1024


class ExportError(Exception):
    """A file could not be written."""


class ImportRefused(ExportError):
    """The file was refused (nothing was imported)."""


def _tables() -> list[str]:
    return [*TABLE_ORDER, *sorted(set(repo.TABLES) - set(TABLE_ORDER))]


def export_data(db: sqlite3.Connection, *, now: datetime) -> dict[str, Any]:
    """Every table as a list of row objects, plus the schema version."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for name in _tables():
        order = _ORDER_BY.get(name, "id")
        tables[name] = [dict(r) for r in db.execute(f"SELECT * FROM {name} ORDER BY {order}")]  # noqa: S608 - fixed names
    return {
        "format": FORMAT,
        "_header": HEADER,
        "schema_version": migrate.current_version(db),
        "exported_utc": int(now.timestamp()),
        "tables": tables,
    }


# --------------------------------------------------------------------------- import


def _validate(db: sqlite3.Connection, data: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ImportRefused("This is not a Momentum export (unknown format).")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ImportRefused("The export has no valid schema_version.")
    if version > migrate.current_version(db):
        raise ImportRefused(f"The export is from a newer version of the app (schema {version}); update the app first.")
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise ImportRefused("The export's tables must be an object.")
    known = set(repo.TABLES)
    for name, rows in tables.items():
        if name not in known:
            raise ImportRefused(f"unknown table {name!r} in the export")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ImportRefused(f"The rows of {name} must be a list of objects.")
        columns = {r["name"] for r in db.execute(f"PRAGMA table_info({name})")}
        for row in rows:
            for column, value in row.items():
                if column not in columns:
                    raise ImportRefused(f"unknown column {column!r} in {name}")
                if value is not None and not isinstance(value, (int, float, str)):
                    raise ImportRefused(f"unsupported value in {name}.{column}")
                if isinstance(value, int) and not -(2**63) <= value < 2**63:
                    raise ImportRefused(f"a number is too large in {name}.{column}")
                if value is not None and column.endswith("_json") and not _is_json(value):
                    raise ImportRefused(f"{name}.{column} is not valid JSON")
    return tables


def _is_json(value: object) -> bool:
    """Every `*_json` column is parsed when pages are drawn, so one bad value would break them until it is removed."""
    if not isinstance(value, str):
        return False
    try:
        json.loads(value)
    except (ValueError, RecursionError):
        return False
    return True


def _app_settings(db: sqlite3.Connection, tables: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Settings rows the app wrote by itself that an import may take over without losing anything.

    The quiet-hours marker (written at first start), and quiet hours (copied from config.toml at first start) only when
    the file holds exactly the same value. Daemon bookkeeping already here is never taken over: see `import_data`.
    """
    incoming = {row.get("key"): row.get("value_json") for row in tables.get("settings", [])}
    keys: list[str] = []
    for key, value in db.execute("SELECT key, value_json FROM settings"):
        if key == QUIET_UNIFIED_KEY or (key in ("quiet_start", "quiet_end") and incoming.get(key) == value):
            keys.append(key)
    return keys


def _is_empty(db: sqlite3.Connection, app_keys: list[str]) -> bool:
    """True when there is nothing an import could overwrite."""
    for name in _tables():
        if name == "settings":
            keys = (row[0] for row in db.execute("SELECT key FROM settings"))
            if any(key not in app_keys and not key.startswith("daemon_") for key in keys):
                return False
        elif db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]:  # noqa: S608 - fixed names
            return False
    return True


def import_data(db: sqlite3.Connection, data: Any, *, now: datetime, replace: bool = False) -> int:
    """Restore an export into an empty database (or over existing data with `replace=True`). Returns rows written."""
    tables = _validate(db, data)
    written = 0
    try:
        with write_tx(db):
            db.execute("PRAGMA defer_foreign_keys=ON")
            own_daemon_keys: set[str] = set()
            if replace:
                for name in reversed(_tables()):
                    db.execute(f"DELETE FROM {name}")  # noqa: S608 - fixed names
            else:  # checked inside the transaction, so nothing can be written between the check and the import
                app_keys = _app_settings(db, tables)
                if not _is_empty(db, app_keys):
                    raise ImportRefused("The database is not empty; import into a fresh database or pass replace=True.")
                db.executemany("DELETE FROM settings WHERE key = ?", [(key,) for key in app_keys])
                # the daemon's rows here are newer than the file's: an old heartbeat or a notice back at "claimed"
                # would make it look down or send the notice again
                own_daemon_keys = {
                    row[0] for row in db.execute("SELECT key FROM settings") if row[0].startswith("daemon_")
                }
            for name in _tables():
                for row in tables.get(name, []):
                    if name == "settings" and row.get("key") in own_daemon_keys:
                        continue
                    repo.insert_row(db, name, row)
                    written += 1
            violations = db.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise ImportRefused(f"The export breaks a link between rows ({len(violations)} bad references).")
    except sqlite3.IntegrityError as exc:
        raise ImportRefused(f"The export breaks a database constraint: {exc}") from exc
    return written


def read_export(path: str | Path) -> dict[str, Any]:
    """Read and parse an export file (not yet validated against a database)."""
    target = Path(path)
    if target.stat().st_size > MAX_FILE_BYTES:
        raise ImportRefused("The export file is too large.")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise ImportRefused("The file is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ImportRefused("The export file must hold a JSON object.")
    return data


# --------------------------------------------------------------------------- files


def _write_private(path: str | Path, text: str) -> Path:
    target = Path(path)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISLNK(info.st_mode):
        raise ExportError(f"{target} is a symlink; refusing to write through it")
    if info is not None and stat.S_ISDIR(info.st_mode):
        raise ExportError(f"{target} is a directory")
    parent = target.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700)
        parent.chmod(0o700)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def write_json_export(db: sqlite3.Connection, path: str | Path, *, now: datetime) -> Path:
    data = export_data(db, now=now)
    return _write_private(path, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False) + "\n")


def _md(text: object) -> str:
    return str(text).replace("\n", " ").strip()


def _quote(text: str) -> str:
    return "\n".join("> " + line for line in text.splitlines()) or ">"


def markdown_text(db: sqlite3.Connection, *, now: datetime) -> str:
    stamp = datetime.fromtimestamp(int(now.timestamp()), now.tzinfo).isoformat()
    lines = [f"<!-- {HEADER} -->", "", "# Momentum export", "", f"Exported: {stamp}", ""]
    tasks = repo.list_tasks(db)
    projects = repo.list_projects(db)

    def task_line(t: sqlite3.Row) -> str:
        bits = [f"status {t['status']}"]
        if t["due_date"]:
            bits.append(f"due {t['due_date']}" + (f" {t['due_time']}" if t["due_time"] else ""))
        if t["estimate_min"]:
            bits.append(f"{t['estimate_min']} min")
        mark = "x" if t["status"] == "done" else " "
        return f"- [{mark}] {_md(t['title'])} ({', '.join(bits)})"

    lines.append("## Goals and projects")
    for g in repo.list_goals(db):
        lines += [
            "",
            f"### {_md(g['statement'])}",
            f"Status: {g['status']}" + (f", target {g['target_date']}" if g["target_date"] else ""),
        ]
        for p in (p for p in projects if p["goal_id"] == g["id"]):
            lines += ["", f"#### {_md(p['title'])}"] + [task_line(t) for t in tasks if t["project_id"] == p["id"]]
    loose_projects = [p for p in projects if p["goal_id"] is None]
    for p in loose_projects:
        lines += ["", f"### Project: {_md(p['title'])}"] + [task_line(t) for t in tasks if t["project_id"] == p["id"]]
    lines += ["", "## Tasks without a project", ""] + [task_line(t) for t in tasks if t["project_id"] is None]
    lines += ["", "## Reminders", ""]
    for r in repo.list_reminders(db):
        when = r["fire_local"] or "repeating"
        lines.append(f"- {_md(r['title'])} ({when}, {r['class']}{'' if r['active'] else ', inactive'})")
    lines += ["", "## Context", ""]
    for c in repo.list_rows(db, "context_sections"):
        lines += [f"### {c['section']} (version {c['version']})", "", c["body"], ""]
    lines += ["## Captures (your original text)", ""]
    for cap in repo.list_captures(db):
        when = datetime.fromtimestamp(cap["created_utc"], now.tzinfo).strftime("%Y-%m-%d %H:%M")
        lines += [f"### {when} ({cap['source']}, {cap['status']})", "", _quote(cap["raw_text"]), ""]
    return "\n".join(lines).rstrip() + "\n"


def write_markdown_export(db: sqlite3.Connection, path: str | Path, *, now: datetime) -> Path:
    return _write_private(path, markdown_text(db, now=now))
