"""SQLite connections with the pragmas every process must use (PLAN section 2.4)."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from momentum._core.db.connection import drop_shared_access

__all__ = ["BUSY_TIMEOUT_MS", "connect", "write_tx"]

BUSY_TIMEOUT_MS = 5000


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection configured for sharing between the web process and the daemon.

    - WAL, foreign keys on, busy_timeout 5000 ms, synchronous FULL, on every connection.
    - Autocommit mode (`isolation_level=None`): transactions are explicit, see `write_tx`.
    - Rows are `sqlite3.Row`. One connection per thread (the default `check_same_thread`).
    - A new database file is created with mode 0600 inside a 0700 parent when we create it.
    - An existing file that others can read loses that access (`drop_shared_access`).
    """
    target = str(path)
    if target != ":memory:":
        file = Path(target)
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not file.exists():
            fd = os.open(file, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        drop_shared_access(file)
    conn = sqlite3.connect(target, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")  # a power cut keeps every commit
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A write transaction that takes the write lock up front (`BEGIN IMMEDIATE`).

    Commits on success, rolls back on any exception. Not re-entrant. Keep it short.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
