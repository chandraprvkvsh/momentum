"""Read-only access to a sibling app's SQLite file (pattern copied from focus-shield's sources/base.py).

Rules: open only `file:<path>?mode=ro` plus `PRAGMA query_only=1`; never `immutable=1`; never write; only fixed
SELECTs on allowlisted tables and columns; check columns with `PRAGMA table_info` first. A problem raises
`Unavailable` with a short reason; callers turn it into "unavailable: reason" and never let it escape.
"""

from __future__ import annotations

import sqlite3
import urllib.parse
from collections.abc import Mapping
from pathlib import Path

__all__ = ["SourceDb", "Unavailable", "check_path", "open_ro", "short"]

BUSY_MS = 1500


class Unavailable(Exception):
    """A source cannot be read. The message is shown to the owner and must not hold secrets."""


def short(exc: BaseException) -> str:
    text = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
    return text


def check_path(path: str | Path | None, home: Path | None = None) -> Path:
    """A source path must be a regular file (not a symlink) that resolves under $HOME."""
    if not path:
        raise Unavailable("no database path configured")
    target = Path(path)
    base = (home or Path.home()).resolve()
    if target.is_symlink():
        raise Unavailable("database path is a symlink; refusing")
    try:
        real = target.resolve(strict=True)
    except OSError:
        raise Unavailable("database file not found") from None
    if not real.is_file():
        raise Unavailable("database path is not a regular file")
    if not real.is_relative_to(base):
        raise Unavailable("database path is outside the home directory")
    return real


def open_ro(path: str | Path | None, home: Path | None = None) -> sqlite3.Connection:
    real = check_path(path, home)
    uri = "file:" + urllib.parse.quote(str(real)) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_MS / 1000, isolation_level=None)
        conn.execute(f"PRAGMA busy_timeout={BUSY_MS}")
        conn.execute("PRAGMA query_only=1")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.Error as exc:
        raise Unavailable(f"cannot open read-only: {short(exc)}") from None
    conn.row_factory = sqlite3.Row
    return conn


class SourceDb:
    """An open read-only connection plus the allowlist of tables and columns this app may touch."""

    def __init__(self, conn: sqlite3.Connection, allowed: Mapping[str, frozenset[str]]) -> None:
        self.conn = conn
        self.allowed = allowed

    def require(self, table: str, columns: set[str] | frozenset[str]) -> None:
        permitted = self.allowed.get(table)
        if permitted is None or not columns <= permitted:
            raise Unavailable(f"internal: {table} columns are not allowlisted")
        have = {str(r["name"]) for r in self.conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            raise Unavailable(f"table {table} is missing")
        missing = sorted(columns - have)
        if missing:
            raise Unavailable(f"{table} has no column {', '.join(missing)}")

    def rows(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        try:
            return self.conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise Unavailable(f"query failed: {short(exc)}") from None

    def close(self) -> None:
        self.conn.close()
