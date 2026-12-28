from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from momentum.db import connection as dbc


def test_pragmas_applied_on_every_connection(tmp_path: Path) -> None:
    for _ in range(2):
        conn = dbc.connect(tmp_path / "x" / "app.db")
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        finally:
            conn.close()


def test_creates_parent_dir_and_private_file(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "app.db"
    dbc.connect(path).close()
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600


def test_existing_loose_file_loses_group_and_other_access(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    dbc.connect(path).close()
    path.chmod(0o644)
    dbc.connect(path).close()
    assert (path.stat().st_mode & 0o777) == 0o600


def test_memory_database_works() -> None:
    conn = dbc.connect(":memory:")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()


def test_rows_are_addressable_by_name(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    row = conn.execute("SELECT 1 AS one").fetchone()
    assert row["one"] == 1


def test_write_tx_commits_and_rolls_back(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    conn.execute("CREATE TABLE t(v INTEGER)")
    with dbc.write_tx(conn):
        conn.execute("INSERT INTO t VALUES (1)")
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    with pytest.raises(RuntimeError), dbc.write_tx(conn):
        conn.execute("INSERT INTO t VALUES (2)")
        raise RuntimeError("boom")
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    assert not conn.in_transaction


def test_write_tx_takes_the_write_lock_immediately(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    a = dbc.connect(path)
    b = dbc.connect(path)
    b.execute("PRAGMA busy_timeout=50")
    a.execute("CREATE TABLE t(v INTEGER)")
    with dbc.write_tx(a), pytest.raises(sqlite3.OperationalError, match="locked"), dbc.write_tx(b):
        pass


def test_write_tx_is_not_reentrant(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    with dbc.write_tx(conn), pytest.raises(sqlite3.OperationalError), dbc.write_tx(conn):
        pass
