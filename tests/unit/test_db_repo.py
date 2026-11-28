from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection as dbc
from momentum.db import migrate, repo

NOW = 1_800_000_000


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = dbc.connect(tmp_path / "app.db")
    migrate.migrate(c, backups_dir=tmp_path / "bk", now=datetime(2027, 1, 1, tzinfo=UTC))
    yield c
    c.close()


def make_instance(conn: sqlite3.Connection, key: str = "2027-01-01", due_utc: int = NOW) -> int:
    rid = repo.insert_reminder(
        conn, NOW, title="meds", fire_local="2027-01-01T08:00", tz="UTC", **{"class": "explicit"}
    )
    iid = repo.insert_instance_once(
        conn, reminder_id=rid, occurrence_key=key, due_local="2027-01-01T08:00", tz="UTC", due_utc=due_utc
    )
    assert iid is not None
    return iid


def test_generic_insert_get_list_update(conn: sqlite3.Connection) -> None:
    tid = repo.insert_task(conn, NOW, title="Write", next_action="Open the doc")
    row = repo.get_task(conn, tid)
    assert row is not None and row["title"] == "Write"
    assert row["created_utc"] == NOW and row["updated_utc"] == NOW and row["status"] == "active"
    assert repo.update_row(conn, "tasks", tid, {"status": "done", "completed_utc": NOW + 5}, now_utc=NOW + 5)
    row = repo.get_task(conn, tid)
    assert row is not None and row["status"] == "done" and row["updated_utc"] == NOW + 5
    repo.insert_task(conn, NOW, title="Other", next_action="x")
    assert len(repo.list_tasks(conn)) == 2
    assert [r["title"] for r in repo.list_tasks(conn, status="done")] == ["Write"]
    assert len(repo.list_tasks(conn, limit=1)) == 1
    assert repo.get_task(conn, 999) is None
    assert not repo.update_row(conn, "tasks", 999, {"status": "done"})
    assert not repo.update_row(conn, "tasks", tid, {})


def test_unknown_table_and_column_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="table"):
        repo.insert_row(conn, "sqlite_master", {"a": 1})
    with pytest.raises(ValueError, match="table"):
        repo.get_row(conn, "tasks; DROP TABLE tasks", 1)
    with pytest.raises(ValueError, match="column"):
        repo.insert_row(conn, "tasks", {"title": "x", "next_action": "y", "evil) VALUES (1); --": 1})
    with pytest.raises(ValueError, match="column"):
        repo.list_rows(conn, "tasks", where={"nope": 1})
    with pytest.raises(ValueError, match="column"):
        repo.list_rows(conn, "tasks", order_by="nope")
    with pytest.raises(ValueError, match="column"):
        repo.update_row(conn, "tasks", 1, {"nope": 1})


def test_every_table_has_insert_get_list_wrappers(conn: sqlite3.Connection) -> None:
    cid = repo.insert_capture(conn, NOW, source="text", raw_text="call mum", tz="UTC", status="new")
    assert repo.get_capture(conn, cid) is not None and len(repo.list_captures(conn)) == 1
    llm = repo.insert_llm_call(conn, NOW, task="parse_capture", model="m", reasoning="none", outcome="ok")
    pid = repo.insert_proposal(
        conn, NOW, batch_id="b", capture_id=cid, origin="capture", kind="task", payload_json="{}", llm_call_id=llm
    )
    assert repo.get_proposal(conn, pid) is not None and len(repo.list_proposals(conn, status="proposed")) == 1
    assert repo.decide_proposal(conn, pid, "accepted", NOW + 1)
    gid = repo.insert_goal(conn, NOW, statement="Run", origin_proposal_id=pid)
    prj = repo.insert_project(conn, NOW, title="P", goal_id=gid)
    rec = repo.insert_recurrence(conn, NOW, rrule="FREQ=DAILY", dtstart_local="2027-01-01T08:00", time_mode="floating")
    tid = repo.insert_task(conn, NOW, title="T", next_action="n", project_id=prj, recurrence_id=rec)
    blk = repo.insert_time_block(
        conn, NOW, title="b", start_local="a", end_local="b", tz="UTC", start_utc=1, end_utc=2, kind="task",
        status="committed", task_id=tid,
    )  # fmt: skip
    repo.insert_reminder(
        conn, NOW, title="r", fire_local="2027-01-01T08:00", tz="UTC", block_id=blk, **{"class": "soft"}
    )
    repo.insert_capacity_override(conn, start_date="2027-01-01", end_date="2027-01-07", cap_factor=0.5)
    repo.insert_availability(conn, weekday=0, start_local="09:00", end_local="17:00", kind="work")
    repo.insert_review(conn, NOW, type="weekly", period_start="2027-01-04", period_end="2027-01-10", facts_json="{}")
    repo.insert_notification(
        conn,
        NOW,
        kind="system",
        soft=0,
        local_date="2027-01-01",
        title="t",
        body="b",
        channel="inbox_only",
        delivered_ok=1,
    )
    repo.set_context_section(conn, "routines", "Gym on Tuesdays", NOW)
    repo.set_context_section(conn, "routines", "Gym on Mondays", NOW + 1)
    sec = repo.get_context_section(conn, "routines")
    assert sec is not None and sec["version"] == 2 and sec["body"] == "Gym on Mondays"
    assert repo.get_context_section(conn, "values") is None
    repo.add_task_dep(conn, tid, repo.insert_task(conn, NOW, title="U", next_action="n"))
    repo.add_task_event(conn, tid, "created", "system", NOW, {"why": "test"})
    for lister in (
        repo.list_goals, repo.list_projects, repo.list_time_blocks, repo.list_reminders, repo.list_recurrences,
        repo.list_notifications, repo.list_capacity_overrides, repo.list_reviews, repo.list_availability,
        repo.list_task_events, repo.list_llm_calls, repo.list_audit_log,
    ):  # fmt: skip
        assert isinstance(lister(conn), list)
    assert repo.get_goal(conn, gid) is not None and repo.get_project(conn, prj) is not None
    assert repo.get_time_block(conn, blk) is not None and repo.get_recurrence(conn, rec) is not None
    assert len(repo.list_task_events(conn, task_id=tid)) == 1
    ev = repo.list_task_events(conn, task_id=tid)[0]
    assert json.loads(ev["detail_json"]) == {"why": "test"}


def test_settings_roundtrip(conn: sqlite3.Connection) -> None:
    assert repo.get_setting(conn, "current_tz", "UTC") == "UTC"
    repo.set_setting(conn, "current_tz", "Europe/Berlin", NOW)
    repo.set_setting(conn, "nudge_budget", {"soft_per_day": 6}, NOW + 1)
    assert repo.get_setting(conn, "current_tz") == "Europe/Berlin"
    assert repo.get_setting(conn, "nudge_budget") == {"soft_per_day": 6}
    assert repo.get_setting(conn, "missing") is None


def test_decide_proposal_only_once(conn: sqlite3.Connection) -> None:
    pid = repo.insert_proposal(conn, NOW, batch_id="b", origin="capture", kind="task", payload_json="{}")
    assert repo.decide_proposal(conn, pid, "edited", NOW + 1)
    assert not repo.decide_proposal(conn, pid, "rejected", NOW + 2)  # already decided
    row = repo.get_proposal(conn, pid)
    assert row is not None and row["status"] == "edited" and row["decided_utc"] == NOW + 1
    with pytest.raises(ValueError, match="status"):
        repo.decide_proposal(conn, pid, "proposed", NOW)


def test_claim_is_conditional_with_rowcount(conn: sqlite3.Connection) -> None:
    iid = make_instance(conn)
    assert repo.claim_instance(conn, iid, NOW)
    assert not repo.claim_instance(conn, iid, NOW)  # second claim loses
    assert repo.mark_delivered(conn, iid, NOW + 1, late_by_s=1)
    assert not repo.mark_delivered(conn, iid, NOW + 2)
    row = repo.get_instance(conn, iid)
    assert row is not None
    assert (row["status"], row["claimed_utc"], row["delivered_utc"], row["late_by_s"]) == ("delivered", NOW, NOW + 1, 1)


def test_stale_claims_return_to_pending(conn: sqlite3.Connection) -> None:
    a, b = make_instance(conn, "2027-01-01"), make_instance(conn, "2027-01-02")
    repo.claim_instance(conn, a, NOW)
    repo.claim_instance(conn, b, NOW + 200)
    assert repo.release_stale_claims(conn, NOW + 301) == 1  # only a is older than 5 minutes
    ra, rb = repo.get_instance(conn, a), repo.get_instance(conn, b)
    assert ra is not None and rb is not None
    assert (ra["status"], ra["claimed_utc"]) == ("pending", None)
    assert rb["status"] == "claimed"


def test_snooze_ack_and_status_changes_are_conditional(conn: sqlite3.Connection) -> None:
    iid = make_instance(conn)
    assert repo.snooze_instance(conn, iid, due_utc=NOW + 600, due_local="2027-01-01T08:10")
    row = repo.get_instance(conn, iid)
    assert row is not None
    assert (row["status"], row["snooze_count"], row["due_utc"], row["due_local"]) == (
        "pending", 1, NOW + 600, "2027-01-01T08:10",
    )  # fmt: skip
    assert repo.snooze_instance(conn, iid, due_utc=NOW + 1200, due_local="2027-01-01T08:20")
    row = repo.get_instance(conn, iid)
    assert row is not None and row["snooze_count"] == 2
    assert repo.acknowledge_instance(conn, iid, NOW + 700)
    assert not repo.acknowledge_instance(conn, iid, NOW + 701)
    assert not repo.snooze_instance(conn, iid, due_utc=NOW, due_local="x")  # already acknowledged
    other = make_instance(conn, "2027-01-02")
    assert repo.set_instance_status(conn, other, "missed", from_statuses=("pending",))
    assert not repo.set_instance_status(conn, other, "digested", from_statuses=("pending",))
    with pytest.raises(ValueError, match="status"):
        repo.set_instance_status(conn, other, "exploded", from_statuses=("missed",))


def test_instance_uniqueness_and_due_listing(conn: sqlite3.Connection) -> None:
    iid = make_instance(conn, "2027-01-01", due_utc=NOW)
    rid = repo.get_instance(conn, iid)["reminder_id"]  # type: ignore[index]
    assert (
        repo.insert_instance_once(
            conn, reminder_id=rid, occurrence_key="2027-01-01", due_local="x", tz="UTC", due_utc=1
        )
        is None
    )
    later = repo.insert_instance_once(
        conn, reminder_id=rid, occurrence_key="2027-01-02", due_local="x", tz="UTC", due_utc=NOW + 100
    )
    assert later is not None
    assert [r["id"] for r in repo.list_due_instances(conn, NOW)] == [iid]
    assert [r["id"] for r in repo.list_due_instances(conn, NOW + 100)] == [iid, later]
    assert repo.list_due_instances(conn, NOW + 100, limit=1)[0]["id"] == iid
    repo.claim_instance(conn, iid, NOW)
    assert [r["id"] for r in repo.list_due_instances(conn, NOW + 100)] == [later]
    assert len(repo.list_due_instances(conn, NOW + 100, statuses=("pending", "claimed"))) == 2


def test_audit_log_writes(conn: sqlite3.Connection) -> None:
    pid = repo.insert_proposal(conn, NOW, batch_id="b", origin="capture", kind="task", payload_json="{}")
    aid = repo.write_audit(
        conn, NOW, table_name="tasks", row_id=7, action="insert", actor="user_confirmed_proposal",
        proposal_id=pid, diff={"title": "x"},
    )  # fmt: skip
    row = conn.execute("SELECT * FROM audit_log WHERE id=?", (aid,)).fetchone()
    assert row["actor"] == "user_confirmed_proposal" and json.loads(row["diff_json"]) == {"title": "x"}
    repo.write_audit(conn, NOW, table_name="tasks", row_id=7, action="update", actor="user")
    assert len(repo.list_audit_log(conn, table_name="tasks")) == 2
    with pytest.raises(sqlite3.IntegrityError):
        repo.write_audit(conn, NOW, table_name="tasks", row_id=7, action="update", actor="intruder")  # type: ignore[arg-type]


def test_confirm_gate_applies_through_repo(conn: sqlite3.Connection) -> None:
    pid = repo.insert_proposal(conn, NOW, batch_id="b", origin="capture", kind="task", payload_json="{}")
    with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
        repo.insert_task(conn, NOW, title="t", next_action="n", origin_proposal_id=pid)
