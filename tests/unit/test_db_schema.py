# ruff: noqa: E501
"""Schema constraints and the confirm-gate triggers from PLAN section 3.2."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection as dbc
from momentum.db import migrate

NOW = 1_800_000_000


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = dbc.connect(tmp_path / "app.db")
    migrate.migrate(c, backups_dir=tmp_path / "bk", now=datetime(2027, 1, 1, tzinfo=UTC))
    yield c
    c.close()


def proposal(conn: sqlite3.Connection, status: str = "proposed", kind: str = "task") -> int:
    cur = conn.execute(
        "INSERT INTO proposals(batch_id, origin, kind, payload_json, status, created_utc) VALUES ('b','capture',?,'{}',?,?)",
        (kind, status, NOW),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def rejects(conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, params)


# ------------------------------------------------------------------ confirm gate
GATED_INSERTS = {
    "goals": "INSERT INTO goals(statement, origin_proposal_id, created_utc, updated_utc) VALUES ('g', ?, 1, 1)",
    "projects": "INSERT INTO projects(title, origin_proposal_id, created_utc, updated_utc) VALUES ('p', ?, 1, 1)",
    "tasks": "INSERT INTO tasks(title, next_action, origin_proposal_id, created_utc, updated_utc) VALUES ('t','n', ?, 1, 1)",
    "time_blocks": "INSERT INTO time_blocks(title, start_local, end_local, tz, start_utc, end_utc, kind, status, origin_proposal_id, created_utc, updated_utc) VALUES ('b','2027-01-01T09:00','2027-01-01T10:00','UTC',1,2,'task','committed', ?, 1, 1)",
    "reminders": "INSERT INTO reminders(title, fire_local, tz, class, origin_proposal_id, created_utc) VALUES ('r','2027-01-01T09:00','UTC','explicit', ?, 1)",
    "capacity_overrides": "INSERT INTO capacity_overrides(start_date, end_date, cap_factor, origin_proposal_id) VALUES ('2027-01-01','2027-01-07',0.5, ?)",
}


@pytest.mark.parametrize("table", sorted(GATED_INSERTS))
@pytest.mark.parametrize("status", ["proposed", "rejected", "expired"])
def test_trigger_aborts_insert_with_unconfirmed_proposal(conn: sqlite3.Connection, table: str, status: str) -> None:
    pid = proposal(conn, status)
    with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
        conn.execute(GATED_INSERTS[table], (pid,))
    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0  # noqa: S608


@pytest.mark.parametrize("table", sorted(GATED_INSERTS))
@pytest.mark.parametrize("status", ["accepted", "edited"])
def test_trigger_allows_insert_with_confirmed_proposal(conn: sqlite3.Connection, table: str, status: str) -> None:
    conn.execute(GATED_INSERTS[table], (proposal(conn, status),))
    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1  # noqa: S608


@pytest.mark.parametrize("table", sorted(GATED_INSERTS))
def test_manual_rows_without_a_proposal_are_allowed(conn: sqlite3.Connection, table: str) -> None:
    conn.execute(GATED_INSERTS[table], (None,))
    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1  # noqa: S608


@pytest.mark.parametrize("table", sorted(GATED_INSERTS))
def test_trigger_blocks_backfilling_or_changing_origin(conn: sqlite3.Connection, table: str) -> None:
    conn.execute(GATED_INSERTS[table], (None,))
    accepted = proposal(conn, "accepted")
    with pytest.raises(sqlite3.IntegrityError, match="origin_proposal_id"):
        conn.execute(f"UPDATE {table} SET origin_proposal_id=?", (accepted,))  # noqa: S608
    conn.execute("DELETE FROM " + table)  # noqa: S608
    conn.execute(GATED_INSERTS[table], (accepted,))
    other = proposal(conn, "accepted")
    with pytest.raises(sqlite3.IntegrityError, match="origin_proposal_id"):
        conn.execute(f"UPDATE {table} SET origin_proposal_id=?", (other,))  # noqa: S608
    with pytest.raises(sqlite3.IntegrityError, match="origin_proposal_id"):
        conn.execute(f"UPDATE {table} SET origin_proposal_id=NULL")  # noqa: S608


def test_other_updates_are_unaffected_by_the_origin_trigger(conn: sqlite3.Connection) -> None:
    conn.execute(GATED_INSERTS["goals"], (proposal(conn, "accepted"),))
    conn.execute("UPDATE goals SET statement='renamed', updated_utc=2")
    conn.execute("UPDATE goals SET origin_proposal_id=origin_proposal_id")


def test_foreign_key_to_missing_proposal_rejected(conn: sqlite3.Connection) -> None:
    rejects(conn, GATED_INSERTS["goals"], (9999,))


# ------------------------------------------------------------------ CHECK constraints
def test_check_constraints_reject_bad_values(conn: sqlite3.Connection) -> None:
    rejects(conn, "INSERT INTO context_sections(section, body, updated_utc) VALUES ('bogus','x',1)")
    rejects(conn, "INSERT INTO context_sections(section, body, updated_utc) VALUES ('other',?,1)", ("x" * 8001,))
    conn.execute("INSERT INTO context_sections(section, body, updated_utc) VALUES ('other',?,1)", ("x" * 8000,))
    rejects(conn, "INSERT INTO context_sections(section, body, updated_utc) VALUES ('other','dup',1)")  # UNIQUE
    rejects(conn, "INSERT INTO availability(weekday,start_local,end_local,kind) VALUES (7,'09:00','10:00','work')")
    rejects(conn, "INSERT INTO availability(weekday,start_local,end_local,kind) VALUES (1,'09:00','10:00','party')")
    rejects(conn, "INSERT INTO captures(source,raw_text,tz,status,created_utc) VALUES ('fax','x','UTC','new',1)")
    rejects(conn, "INSERT INTO captures(source,raw_text,tz,status,created_utc) VALUES ('text','','UTC','new',1)")
    rejects(conn, "INSERT INTO captures(source,raw_text,tz,status,created_utc) VALUES ('text','x','UTC','weird',1)")
    rejects(
        conn,
        "INSERT INTO captures(source,raw_text,tz,status,created_utc) VALUES ('text',?,'UTC','new',1)",
        ("y" * 8001,),
    )
    rejects(conn, "INSERT INTO llm_calls(task,model,reasoning,outcome,created_utc) VALUES ('t','m','none','bad',1)")
    rejects(
        conn, "INSERT INTO proposals(batch_id,origin,kind,payload_json,created_utc) VALUES ('b','nope','task','{}',1)"
    )
    rejects(
        conn,
        "INSERT INTO proposals(batch_id,origin,kind,payload_json,created_utc) VALUES ('b','capture','nope','{}',1)",
    )
    rejects(
        conn,
        "INSERT INTO proposals(batch_id,origin,kind,payload_json,status,created_utc) VALUES ('b','capture','task','{}','maybe',1)",
    )
    rejects(conn, "INSERT INTO goals(statement,created_utc,updated_utc) VALUES (?,1,1)", ("s" * 301,))
    rejects(conn, "INSERT INTO goals(statement,review_cadence,created_utc,updated_utc) VALUES ('s','daily',1,1)")
    rejects(conn, "INSERT INTO goals(statement,status,created_utc,updated_utc) VALUES ('s','nope',1,1)")
    rejects(conn, "INSERT INTO projects(title,status,created_utc,updated_utc) VALUES ('p','nope',1,1)")
    rejects(
        conn,
        "INSERT INTO recurrences(rrule,dtstart_local,time_mode,created_utc) VALUES ('FREQ=DAILY','2027-01-01T09:00','sideways',1)",
    )


def test_task_constraints(conn: sqlite3.Connection) -> None:
    base = "INSERT INTO tasks(title,next_action,{col},created_utc,updated_utc) VALUES ('t','n',{val},1,1)"
    rejects(conn, base.format(col="estimate_min", val="4"))
    rejects(conn, base.format(col="estimate_min", val="481"))
    rejects(conn, base.format(col="energy", val="'wild'"))
    rejects(conn, base.format(col="priority", val="0"))
    rejects(conn, base.format(col="priority", val="4"))
    rejects(conn, base.format(col="status", val="'nope'"))
    rejects(conn, base.format(col="due_time", val="'09:00'"))  # due_time without due_date
    rejects(conn, "INSERT INTO tasks(title,next_action,created_utc,updated_utc) VALUES (?, 'n',1,1)", ("t" * 201,))
    conn.execute(base.format(col="estimate_min", val="5"))
    conn.execute(base.format(col="estimate_min", val="480"))
    conn.execute(
        "INSERT INTO tasks(title,next_action,due_date,due_time,created_utc,updated_utc) VALUES ('t','n','2027-01-01','09:00',1,1)"
    )


def test_task_deps_constraints(conn: sqlite3.Connection) -> None:
    for i in (1, 2):
        conn.execute("INSERT INTO tasks(id,title,next_action,created_utc,updated_utc) VALUES (?, 't','n',1,1)", (i,))
    rejects(conn, "INSERT INTO task_deps(task_id, depends_on_id) VALUES (1,1)")
    conn.execute("INSERT INTO task_deps(task_id, depends_on_id) VALUES (1,2)")
    rejects(conn, "INSERT INTO task_deps(task_id, depends_on_id) VALUES (1,2)")
    conn.execute("DELETE FROM tasks WHERE id=2")  # cascade
    assert conn.execute("SELECT count(*) FROM task_deps").fetchone()[0] == 0


def test_time_block_constraints(conn: sqlite3.Connection) -> None:
    ins = (
        "INSERT INTO time_blocks(title,start_local,end_local,tz,start_utc,end_utc,kind,status,recurrence_id,occurrence_date,created_utc,updated_utc)"
        " VALUES ('b','a','b','UTC',?,?,?,?,?,?,1,1)"
    )
    rejects(conn, ins, (10, 10, "task", "committed", None, None))  # end must be after start
    rejects(conn, ins, (10, 20, "nap", "committed", None, None))
    rejects(conn, ins, (10, 20, "task", "pending", None, None))
    conn.execute(
        "INSERT INTO recurrences(id,rrule,dtstart_local,time_mode,created_utc) VALUES (1,'FREQ=DAILY','2027-01-01T09:00','floating',1)"
    )
    conn.execute(ins, (10, 20, "task", "committed", 1, "2027-01-01"))
    rejects(conn, ins, (10, 20, "task", "committed", 1, "2027-01-01"))  # UNIQUE(recurrence_id, occurrence_date)
    conn.execute(ins, (10, 20, "task", "committed", 1, "2027-01-02"))


def test_reminder_and_instance_constraints(conn: sqlite3.Connection) -> None:
    rejects(
        conn, "INSERT INTO reminders(title,class,created_utc) VALUES ('r','explicit',1)"
    )  # needs fire_local or recurrence
    rejects(
        conn,
        "INSERT INTO reminders(title,fire_local,tz,class,created_utc) VALUES ('r','2027-01-01T09:00','UTC','loud',1)",
    )
    conn.execute(
        "INSERT INTO reminders(id,title,fire_local,tz,class,created_utc) VALUES (1,'r','2027-01-01T09:00','UTC','soft',1)"
    )
    ins = "INSERT INTO reminder_instances(reminder_id,occurrence_key,due_local,tz,due_utc,status) VALUES (1,?,'2027-01-01T09:00','UTC',1,?)"
    rejects(conn, ins, ("2027-01-01", "exploded"))
    conn.execute(ins, ("2027-01-01", "pending"))
    rejects(conn, ins, ("2027-01-01", "pending"))  # UNIQUE(reminder_id, occurrence_key)
    row = conn.execute("SELECT snooze_count, dst_adjusted FROM reminder_instances").fetchone()
    assert (row[0], row[1]) == (0, 0)
    conn.execute("DELETE FROM reminders WHERE id=1")  # cascade
    assert conn.execute("SELECT count(*) FROM reminder_instances").fetchone()[0] == 0


def test_notification_capacity_review_event_audit_constraints(conn: sqlite3.Connection) -> None:
    rejects(
        conn,
        "INSERT INTO notifications(kind,soft,local_date,title,body,channel,delivered_ok,created_utc) VALUES ('spam',0,'2027-01-01','t','b','desktop',1,1)",
    )
    rejects(
        conn,
        "INSERT INTO notifications(kind,soft,local_date,title,body,channel,delivered_ok,created_utc) VALUES ('reminder',0,'2027-01-01','t','b','pigeon',1,1)",
    )
    conn.execute(
        "INSERT INTO notifications(kind,soft,local_date,title,body,channel,delivered_ok,created_utc) VALUES ('reminder',0,'2027-01-01','t','b','desktop',1,1)"
    )
    rejects(
        conn, "INSERT INTO capacity_overrides(start_date,end_date,cap_factor) VALUES ('2027-01-01','2027-01-07',0.1)"
    )
    rejects(
        conn, "INSERT INTO capacity_overrides(start_date,end_date,cap_factor) VALUES ('2027-01-01','2027-01-07',1.1)"
    )
    rejects(
        conn, "INSERT INTO capacity_overrides(start_date,end_date,cap_factor) VALUES ('2027-01-08','2027-01-07',0.5)"
    )
    rejects(
        conn,
        "INSERT INTO reviews(type,period_start,period_end,facts_json,created_utc) VALUES ('monthly','a','b','{}',1)",
    )
    conn.execute(
        "INSERT INTO reviews(type,period_start,period_end,facts_json,created_utc) VALUES ('weekly','2027-01-04','2027-01-10','{}',1)"
    )
    rejects(
        conn,
        "INSERT INTO reviews(type,period_start,period_end,facts_json,created_utc) VALUES ('weekly','2027-01-04','2027-01-10','{}',1)",
    )
    conn.execute("INSERT INTO tasks(id,title,next_action,created_utc,updated_utc) VALUES (1,'t','n',1,1)")
    rejects(conn, "INSERT INTO task_events(task_id,event,actor,created_utc) VALUES (1,'exploded','user',1)")
    rejects(conn, "INSERT INTO task_events(task_id,event,actor,created_utc) VALUES (1,'done','robot',1)")
    conn.execute("INSERT INTO task_events(task_id,event,actor,created_utc) VALUES (1,'done','user',1)")
    rejects(conn, "INSERT INTO audit_log(table_name,row_id,action,actor,created_utc) VALUES ('t',1,'upsert','user',1)")
    rejects(conn, "INSERT INTO audit_log(table_name,row_id,action,actor,created_utc) VALUES ('t',1,'insert','bot',1)")
    conn.execute(
        "INSERT INTO audit_log(table_name,row_id,action,actor,created_utc) VALUES ('t',1,'insert','user_confirmed_proposal',1)"
    )


def test_indexes_exist(conn: sqlite3.Connection) -> None:
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {
        "ix_prop_status",
        "ix_tasks_status_due",
        "ix_blocks_time",
        "ix_ri_due",
        "ix_notif_unread",
        "ix_notif_budget",
        "ix_events",
    } <= names


def test_foreign_keys_are_enforced(conn: sqlite3.Connection) -> None:
    rejects(conn, "INSERT INTO tasks(title,next_action,project_id,created_utc,updated_utc) VALUES ('t','n',99,1,1)")
    conn.execute("INSERT INTO projects(id,title,created_utc,updated_utc) VALUES (1,'p',1,1)")
    conn.execute("INSERT INTO tasks(id,title,next_action,project_id,created_utc,updated_utc) VALUES (1,'t','n',1,1,1)")
    conn.execute("DELETE FROM projects WHERE id=1")  # ON DELETE SET NULL
    assert conn.execute("SELECT project_id FROM tasks").fetchone()[0] is None
