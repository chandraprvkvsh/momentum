from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection as dbc
from momentum.db import migrate

NOW = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)

EXPECTED_TABLES = {
    "settings", "context_sections", "availability", "captures", "llm_calls", "proposals", "goals", "projects",
    "recurrences", "tasks", "task_deps", "time_blocks", "reminders", "reminder_instances", "notifications",
    "capacity_overrides", "reviews", "task_events", "audit_log",
}  # fmt: skip


def tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return {r[0] for r in rows}


def test_applies_to_empty_database(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    assert migrate.current_version(conn) == 0
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert result.applied[:2] == (1, 2)
    assert result.backup is None  # nothing to back up for an empty database
    assert migrate.current_version(conn) == migrate.latest_version() >= 1
    assert tables(conn) >= EXPECTED_TABLES


def test_idempotent_and_keeps_user_version(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    again = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert again.applied == ()
    assert again.backup is None
    assert migrate.current_version(conn) == migrate.latest_version()


def test_backup_made_before_migrating_existing_database(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    conn = dbc.connect(path)
    conn.execute("CREATE TABLE legacy(v INTEGER)")
    conn.execute("INSERT INTO legacy VALUES (42)")
    conn.execute("PRAGMA user_version=0")
    # an existing populated database at version 0 is backed up before the first migration
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert result.backup is not None
    assert result.backup.name == "app-0-20270102T030405Z.db"
    assert (result.backup.stat().st_mode & 0o777) == 0o600
    copy = sqlite3.connect(result.backup)
    assert copy.execute("SELECT v FROM legacy").fetchone()[0] == 42
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 0
    copy.close()


def test_backup_name_never_overwrites(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    conn.execute("CREATE TABLE legacy(v INTEGER)")
    bk = tmp_path / "bk"
    bk.mkdir()
    (bk / "app-0-20270102T030405Z.db").write_bytes(b"keep me")
    result = migrate.migrate(conn, backups_dir=bk, now=NOW)
    assert result.backup is not None and result.backup.name != "app-0-20270102T030405Z.db"
    assert (bk / "app-0-20270102T030405Z.db").read_bytes() == b"keep me"


def test_database_newer_than_code_is_refused(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    conn.execute(f"PRAGMA user_version={migrate.latest_version() + 1}")
    with pytest.raises(migrate.SchemaTooNewError):
        migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    with pytest.raises(migrate.SchemaTooNewError):
        migrate.assert_schema_supported(conn)


def test_assert_schema_supported_ok_when_current_or_older(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    migrate.assert_schema_supported(conn)  # version 0 is older, fine
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    migrate.assert_schema_supported(conn)


def test_failed_migration_rolls_back_and_keeps_version(tmp_path: Path) -> None:
    mig = tmp_path / "migs"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("CREATE TABLE a(x INTEGER);\n")
    (mig / "0002_b.sql").write_text("CREATE TABLE b(x INTEGER);\nCREATE TABLE a(x INTEGER);\n")
    conn = dbc.connect(tmp_path / "app.db")
    with pytest.raises(migrate.MigrationError, match="0002"):
        migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=mig)
    assert migrate.current_version(conn) == 1
    assert "b" not in tables(conn) and "a" in tables(conn)
    assert not conn.in_transaction


def test_migrations_are_discovered_in_numeric_order_and_validated(tmp_path: Path) -> None:
    mig = tmp_path / "migs"
    mig.mkdir()
    (mig / "0002_second.sql").write_text("CREATE TABLE s(x INTEGER);")
    (mig / "0001_first.sql").write_text("CREATE TABLE f(x INTEGER);")
    (mig / "notes.txt").write_text("ignored")
    assert [m.version for m in migrate.discover(mig)] == [1, 2]
    (mig / "0004_gap.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="gap"):
        migrate.discover(mig)


def test_duplicate_migration_numbers_rejected(tmp_path: Path) -> None:
    mig = tmp_path / "migs"
    mig.mkdir()
    (mig / "0001_a.sql").write_text("SELECT 1;")
    (mig / "0001_b.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="duplicate"):
        migrate.discover(mig)


def test_upgrade_from_previous_version_fixture(tmp_path: Path) -> None:
    """A database made by migration 1 only is upgraded by a later migration, forward-only."""
    mig = tmp_path / "migs"
    mig.mkdir()
    real = migrate.discover()
    (mig / "0001_init.sql").write_text(real[0].sql)
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=mig)
    conn.execute("INSERT INTO settings(key, value_json, updated_utc) VALUES ('k', '1', 0)")
    (mig / "0002_more.sql").write_text(
        "CREATE TABLE extra(id INTEGER PRIMARY KEY);\n"
        "CREATE TRIGGER extra_t BEFORE INSERT ON extra BEGIN SELECT 1; END;\n"
    )
    res = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=mig)
    assert res.applied == (2,) and res.backup is not None
    assert migrate.current_version(conn) == 2
    assert conn.execute("SELECT value_json FROM settings WHERE key='k'").fetchone()[0] == "1"
    assert "extra" in tables(conn)


def test_split_statements_handles_triggers_and_comments() -> None:
    sql = "-- hi\nCREATE TABLE t(x);\nCREATE TRIGGER g BEFORE INSERT ON t BEGIN SELECT 1; SELECT 2; END;\n-- tail\n"
    parts = migrate.split_statements(sql)
    assert len(parts) == 2 and parts[1].startswith("CREATE TRIGGER")
