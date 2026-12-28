"""Migration 0002 (P12): proposals.origin gains `adjustment`, proposals.kind gains `availability_change` and
`preference`. Additive: nothing else changes. Forward-only: an older build refuses a newer database."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection as dbc
from momentum.db import migrate

NOW = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
CHILDREN = ("goals", "projects", "tasks", "time_blocks", "reminders", "capacity_overrides", "audit_log")
ALL_TABLES = (
    "settings", "context_sections", "availability", "captures", "llm_calls", "proposals", "goals", "projects",
    "recurrences", "tasks", "task_deps", "time_blocks", "reminders", "reminder_instances", "notifications",
    "capacity_overrides", "reviews", "task_events", "audit_log",
)  # fmt: skip


def only_first(tmp_path: Path) -> Path:
    mig = tmp_path / "migs-v1"
    mig.mkdir()
    first = migrate.discover()[0]
    (mig / first.name).write_text(first.sql)
    return mig


def first_two(tmp_path: Path) -> Path:
    """Migrations 1 and 2 only: this file pins what 0002 does, so later migrations are kept out of it."""
    mig = tmp_path / "migs-v2"
    mig.mkdir()
    for m in migrate.discover()[:2]:
        (mig / m.name).write_text(m.sql)
    return mig


def dump(conn: sqlite3.Connection, table: str) -> list[tuple[object, ...]]:
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]  # noqa: S608


def v1_database(tmp_path: Path) -> sqlite3.Connection:
    """The previous fixture: a version-1 database with rows that point at proposals from every child table."""
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=only_first(tmp_path))
    assert migrate.current_version(conn) == 1
    ex = conn.execute
    ex("INSERT INTO captures(source,raw_text,tz,status,created_utc) VALUES ('text','x','UTC','done',1)")
    ex("INSERT INTO llm_calls(task,model,reasoning,outcome,created_utc) VALUES ('t','m','none','ok',1)")
    for pid, origin, status in ((1, "capture", "accepted"), (2, "review", "proposed"), (3, "replan", "edited")):
        ex(
            "INSERT INTO proposals(id,batch_id,capture_id,origin,kind,payload_json,status,llm_call_id,created_utc)"
            " VALUES (?,?,1,?,'task','{\"a\":1}',?,1,?)",
            (pid, f"b{pid}", origin, status, 10 + pid),
        )
    ex("INSERT INTO goals(statement,origin_proposal_id,created_utc,updated_utc) VALUES ('g',1,1,1)")
    ex("INSERT INTO projects(title,origin_proposal_id,created_utc,updated_utc) VALUES ('p',1,1,1)")
    ex("INSERT INTO tasks(title,next_action,origin_proposal_id,created_utc,updated_utc) VALUES ('t','n',1,1,1)")
    ex("INSERT INTO tasks(title,next_action,created_utc,updated_utc) VALUES ('t2','n',1,1)")
    ex("UPDATE proposals SET dedupe_of_task_id=2 WHERE id=2")
    ex(
        "INSERT INTO time_blocks(title,start_local,end_local,tz,start_utc,end_utc,kind,status,origin_proposal_id,"
        "created_utc,updated_utc) VALUES ('b','2027-01-01T09:00','2027-01-01T10:00','UTC',1,2,'task','committed',3,1,1)"
    )
    ex(
        "INSERT INTO reminders(title,fire_local,tz,class,origin_proposal_id,created_utc)"
        " VALUES ('r','2027-01-01T09:00','UTC','explicit',1,1)"
    )
    ex(
        "INSERT INTO capacity_overrides(start_date,end_date,cap_factor,origin_proposal_id)"
        " VALUES ('2027-01-01','2027-01-07',0.5,3)"
    )
    ex(
        "INSERT INTO audit_log(table_name,row_id,action,actor,proposal_id,created_utc)"
        " VALUES ('tasks',1,'insert','user_confirmed_proposal',1,1)"
    )
    return conn


def schema_names(conn: sqlite3.Connection, kind: str) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type=? AND name NOT LIKE 'sqlite_%'", (kind,))
    return {r[0] for r in rows}


def test_the_first_two_migrations_are_in_place_and_there_is_no_down_migration() -> None:
    found = migrate.discover()
    assert [m.version for m in found][:2] == [1, 2]
    assert "adjust" in found[1].name
    assert not [m for m in found if "down" in m.name.lower()]


def test_upgrade_from_the_previous_fixture_keeps_every_row_byte_identical(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    before = {t: dump(conn, t) for t in ALL_TABLES}
    cols_before = [tuple(r) for r in conn.execute("PRAGMA table_info(proposals)")]
    tables_before = schema_names(conn, "table")
    indexes_before = schema_names(conn, "index")
    triggers_before = schema_names(conn, "trigger")
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=first_two(tmp_path))
    assert result.applied == (2,)
    assert result.backup is not None and result.backup.name.startswith("app-1-")
    assert migrate.current_version(conn) == 2
    assert {t: dump(conn, t) for t in ALL_TABLES} == before, "no row of any table changed"
    assert [tuple(r) for r in conn.execute("PRAGMA table_info(proposals)")] == cols_before
    assert schema_names(conn, "table") == tables_before, "no table added, none left over (no proposals_v1)"
    assert schema_names(conn, "index") == indexes_before
    assert schema_names(conn, "trigger") == triggers_before
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_the_backup_taken_before_the_upgrade_is_the_old_version(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert result.backup is not None
    copy = sqlite3.connect(result.backup)
    try:
        assert copy.execute("PRAGMA user_version").fetchone()[0] == 1
        assert copy.execute("SELECT count(*) FROM proposals").fetchone()[0] == 3
    finally:
        copy.close()


def test_child_tables_still_reference_proposals_and_the_gate_triggers_still_work(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    for child in CHILDREN:
        targets = {r["table"] for r in conn.execute(f"PRAGMA foreign_key_list({child})")}
        assert "proposals" in targets, child
        assert not any("v1" in t or "old" in t for t in targets)
    ex = conn.execute
    ex(
        "INSERT INTO proposals(batch_id,origin,kind,payload_json,status,created_utc)"
        " VALUES ('n','adjustment','defer','{}','proposed',99)"
    )
    new_id = conn.execute("SELECT max(id) FROM proposals").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
        ex("INSERT INTO goals(statement,origin_proposal_id,created_utc,updated_utc) VALUES ('g2',?,1,1)", (new_id,))
    ex("UPDATE proposals SET status='accepted' WHERE id=?", (new_id,))
    ex("INSERT INTO goals(statement,origin_proposal_id,created_utc,updated_utc) VALUES ('g2',?,1,1)", (new_id,))
    with pytest.raises(sqlite3.IntegrityError, match="origin_proposal_id is immutable"):
        ex("UPDATE goals SET origin_proposal_id=1 WHERE statement='g2'")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        ex(
            "INSERT INTO audit_log(table_name,row_id,action,actor,proposal_id,created_utc)"
            " VALUES ('t',1,'insert','user',9999,1)"
        )


def test_new_origin_and_kinds_are_accepted_and_nothing_else_is(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)

    def put(origin: str, kind: str) -> None:
        conn.execute(
            "INSERT INTO proposals(batch_id,origin,kind,payload_json,created_utc) VALUES ('b',?,?,'{}',1)",
            (origin, kind),
        )

    for kind in ("defer", "shrink", "split", "carry", "capacity_change", "availability_change", "preference"):
        put("adjustment", kind)
    for origin in ("capture", "decompose", "schedule", "replan", "review", "energy"):
        put(origin, "task")  # the old values keep working
    with pytest.raises(sqlite3.IntegrityError):
        put("autopilot", "task")
    with pytest.raises(sqlite3.IntegrityError):
        put("adjustment", "delete_everything")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO proposals(batch_id,origin,kind,payload_json,status,created_utc)"
            " VALUES ('b','adjustment','defer','{}','maybe',1)"
        )


def test_pragmas_are_back_to_normal_after_the_upgrade(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA defer_foreign_keys").fetchone()[0] == 0
    # a later ALTER still renames references the modern way
    conn.execute("CREATE TABLE zz(id INTEGER PRIMARY KEY, p INTEGER REFERENCES proposals(id))")
    conn.execute("ALTER TABLE zz RENAME TO zz2")
    assert {r["table"] for r in conn.execute("PRAGMA foreign_key_list(zz2)")} == {"proposals"}


def test_running_it_again_does_nothing(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    again = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert again.applied == () and again.backup is None


def test_a_fresh_database_gets_both_migrations(tmp_path: Path) -> None:
    conn = dbc.connect(tmp_path / "app.db")
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    assert result.applied[:2] == (1, 2)
    assert migrate.current_version(conn) == migrate.latest_version() >= 2


def test_an_older_build_refuses_a_version_2_database(tmp_path: Path) -> None:
    """Forward-only: the code that only knows migration 1 must not touch a database at version 2."""
    conn = dbc.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=first_two(tmp_path))
    assert migrate.current_version(conn) == 2
    old = only_first(tmp_path)
    with pytest.raises(migrate.SchemaTooNewError):
        migrate.assert_schema_supported(conn, old)
    with pytest.raises(migrate.SchemaTooNewError):
        migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=old)
    assert migrate.current_version(conn) == 2
    conn.execute(
        "INSERT INTO proposals(batch_id,origin,kind,payload_json,created_utc) VALUES ('b','adjustment','defer','{}',1)"
    )  # the data an old build would not understand is still intact


def test_a_failing_upgrade_rolls_back_whole(tmp_path: Path) -> None:
    conn = v1_database(tmp_path)
    before = {t: dump(conn, t) for t in ALL_TABLES}
    schema_before = conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()
    real = migrate.discover()
    mig = tmp_path / "migs-broken"
    mig.mkdir()
    (mig / real[0].name).write_text(real[0].sql)
    (mig / real[1].name).write_text(real[1].sql + "\nCREATE TABLE settings(x INTEGER);\n")  # fails after the rebuild
    with pytest.raises(migrate.MigrationError, match="0002"):
        migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW, migrations_dir=mig)
    assert migrate.current_version(conn) == 1
    assert not conn.in_transaction
    assert {t: dump(conn, t) for t in ALL_TABLES} == before
    assert conn.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall() == schema_before
    assert conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0
