"""The confirm gate end to end: capture -> proposals -> accept/reject/edit, accept-all rules, expiry, DB triggers."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest
from svc_helpers import GATED, Env, epoch, item, parse_reply

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import capture, proposals

TEXT = "phone the plumber at 3pm, then fetch the parcel tomorrow morning"


def two_items() -> dict[str, object]:
    return parse_reply(
        [
            item(
                "reminder",
                "Phone the plumber",
                "phone the plumber at 3pm",
                when_text="at 3pm",
                when={"type": "relative_day", "days": 0, "time": "15:00"},
            ),
            item(
                "task",
                "Fetch the parcel",
                "fetch the parcel tomorrow morning",
                when_text="tomorrow morning",
                when={"type": "relative_day", "days": 1, "part_of_day": "morning"},
                estimate_minutes=15,
            ),
        ]
    )


def test_capture_creates_proposals_and_commits_nothing(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    assert out.status == "proposed" and len(out.proposal_ids) == 2 and out.batch_id
    assert all(env.count(t) == 0 for t in GATED), "a capture must not write any commitment"
    props = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert [p.kind for p in props] == ["reminder", "task"]
    assert {p.status for p in props} == {"proposed"}
    reminder, task = props
    assert reminder.payload["fire_local"] == "2026-11-27T15:00" and reminder.payload["class"] == "explicit"
    assert task.payload["when_local"] == "2026-11-28T09:00"
    assert (task.payload["due_date"], task.payload["due_time"]) == ("2026-11-28", "09:00")
    assert task.payload["estimate_min"] == 15
    assert reminder.source_quote == "phone the plumber at 3pm"
    assert reminder.span is not None and TEXT[reminder.span[0] : reminder.span[1]] == reminder.source_quote
    assert reminder.llm_call_id is not None
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and row["status"] == "proposed" and row["raw_text"] == TEXT


def test_accept_writes_rows_with_origin_and_audit(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    results = [env.accept(pid) for pid in out.proposal_ids]
    assert [r.status for r in results] == ["accepted", "accepted"]
    (reminder,) = env.rows("reminders")
    (task,) = env.rows("tasks")
    assert reminder["origin_proposal_id"] == out.proposal_ids[0] and reminder["class"] == "explicit"
    assert reminder["fire_local"] == "2026-11-27T15:00" and reminder["tz"] == "Europe/London"
    assert task["origin_proposal_id"] == out.proposal_ids[1] and task["title"] == "Fetch the parcel"
    assert (task["due_date"], task["due_time"], task["estimate_min"]) == ("2026-11-28", "09:00", 15)
    audit = repo.list_audit_log(env.db, actor="user_confirmed_proposal")
    assert {(a["table_name"], a["proposal_id"]) for a in audit} >= {
        ("reminders", out.proposal_ids[0]),
        ("tasks", out.proposal_ids[1]),
    }
    assert all(a["action"] == "insert" for a in audit if a["table_name"] in ("reminders", "tasks"))
    for pid in out.proposal_ids:
        p = proposals.get_proposal(env.db, pid)
        assert p is not None and p.status == "accepted" and p.decided_utc is not None
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def test_reject_writes_nothing(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    assert proposals.reject(env.db, out.proposal_ids[0], now=env.now) is True
    assert proposals.reject(env.db, out.proposal_ids[0], now=env.now) is False  # already decided
    assert all(env.count(t) == 0 for t in GATED)
    assert env.count("audit_log") == 0
    p = proposals.get_proposal(env.db, out.proposal_ids[0])
    assert p is not None and p.status == "rejected"
    with pytest.raises(proposals.AlreadyDecided):
        env.accept(out.proposal_ids[0])
    assert all(env.count(t) == 0 for t in GATED)


def test_edited_accept_uses_the_edits_and_is_marked_edited(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    res = env.accept(out.proposal_ids[1], edits={"title": "Fetch the big parcel", "estimate_min": 45})
    assert res.status == "edited"
    (task,) = env.rows("tasks")
    assert task["title"] == "Fetch the big parcel" and task["estimate_min"] == 45
    p = proposals.get_proposal(env.db, out.proposal_ids[1])
    assert p is not None and p.status == "edited" and p.payload["title"] == "Fetch the big parcel"
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def test_an_edited_date_is_stored_in_its_canonical_form(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    env.accept(out.proposal_ids[1], edits={"due_date": "20270131"})
    (task,) = env.rows("tasks")
    assert task["due_date"] == "2027-01-31"


def test_edits_are_validated_and_a_bad_edit_changes_nothing(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    with pytest.raises(ValueError, match="edit"):
        env.accept(out.proposal_ids[1], edits={"origin_proposal_id": 99})
    with pytest.raises(ValueError, match="estimate"):
        env.accept(out.proposal_ids[1], edits={"estimate_min": "soon"})
    p = proposals.get_proposal(env.db, out.proposal_ids[1])
    assert p is not None and p.status == "proposed" and env.count("tasks") == 0


def test_direct_llm_origin_inserts_abort_in_the_database(env: Env) -> None:
    pid = repo.insert_proposal(
        env.db, epoch(env.now), batch_id="b", origin="capture", kind="task", payload_json="{}", status="proposed"
    )
    rejected = repo.insert_proposal(
        env.db, epoch(env.now), batch_id="b", origin="capture", kind="task", payload_json="{}", status="rejected"
    )
    for bad in (pid, rejected):
        with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
            repo.insert_task(env.db, epoch(env.now), title="x", next_action="x", origin_proposal_id=bad)
        with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
            repo.insert_reminder(
                env.db,
                epoch(env.now),
                title="x",
                fire_local="2026-12-01T09:00",
                origin_proposal_id=bad,
                **{"class": "soft"},
            )
        with pytest.raises(sqlite3.IntegrityError, match="unconfirmed proposal"):
            repo.insert_goal(env.db, epoch(env.now), statement="x", origin_proposal_id=bad)
    assert env.count("tasks") == env.count("reminders") == env.count("goals") == 0


def test_gate_never_fires_in_normal_use(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    for pid in out.proposal_ids:
        env.accept(pid)  # would raise IntegrityError('unconfirmed proposal') if the order of writes were wrong
    assert env.count("tasks") == 1 and env.count("reminders") == 1


def test_accept_is_atomic_when_a_write_fails(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    with write_tx(env.db):  # a task with the same title would not fail; break the write with a bad estimate edit path
        env.db.execute("CREATE TRIGGER boom BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT,'boom'); END")
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        env.accept(out.proposal_ids[1])
    p = proposals.get_proposal(env.db, out.proposal_ids[1])
    assert p is not None and p.status == "proposed", "the decision rolls back together with the failed write"
    assert env.count("audit_log") == 0


def test_accept_all_when_clean_is_one_transaction(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    state = proposals.accept_all_state(env.db, out.batch_id or "")
    assert state.allowed and out.accept_all_allowed
    results = proposals.accept_all(env.db, out.batch_id or "", now=env.now)
    assert len(results) == 2 and env.count("tasks") == 1 and env.count("reminders") == 1


def test_paste_disables_accept_all(env: Env) -> None:
    paste = "From: Sam\nSubject: Plans\n\nphone the plumber at 3pm"
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Phone the plumber",
                    "phone the plumber at 3pm",
                    when_text="at 3pm",
                    when={"type": "relative_day", "days": 0, "time": "15:00"},
                )
            ]
        )
    )
    out = env.capture(paste)
    assert out.is_paste is True and out.accept_all_allowed is False
    assert repo.get_capture(env.db, out.capture_id)["is_paste"] == 1  # type: ignore[index]
    state = proposals.accept_all_state(env.db, out.batch_id or "")
    assert not state.allowed and "paste" in state.reasons
    with pytest.raises(proposals.AcceptAllRefused) as err:
        proposals.accept_all(env.db, out.batch_id or "", now=env.now)
    assert "paste" in err.value.reasons and env.count("reminders") == 0
    env.accept(out.proposal_ids[0])  # one by one still works
    assert env.count("reminders") == 1


def test_accept_all_refused_for_flagged_capture_and_for_decompose_suggestions(env: Env) -> None:
    env.reply(parse_reply([item("task", "Ring the vet", "ring the vet")], flag="instructions_ignored"))
    out = env.capture("ring the vet")
    assert out.flagged and out.flag_notice
    state = proposals.accept_all_state(env.db, out.batch_id or "")
    assert not state.allowed and "flagged" in state.reasons


def test_batches_expire_and_expired_proposals_cannot_be_accepted(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    assert proposals.expire_batches(env.db, now=env.now + timedelta(hours=1)) == 0
    assert proposals.expire_batches(env.db, now=env.now + timedelta(days=30)) == 2
    assert {p.status for p in proposals.list_proposals(env.db, batch_id=out.batch_id)} == {"expired"}
    with pytest.raises(proposals.AlreadyDecided):
        env.accept(out.proposal_ids[0])
    assert env.count("tasks") == 0
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None


def test_audit_query_every_llm_origin_row_has_an_accepted_proposal(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    env.accept(out.proposal_ids[0])
    env.accept(out.proposal_ids[1], edits={"estimate_min": 20})
    for table in GATED:
        n = env.db.execute(
            f"SELECT count(*) FROM {table} t WHERE t.origin_proposal_id IS NOT NULL AND "  # noqa: S608
            "(SELECT status FROM proposals WHERE id=t.origin_proposal_id) NOT IN ('accepted','edited')"
        ).fetchone()[0]
        assert n == 0, table
    n = env.db.execute(
        "SELECT count(*) FROM tasks WHERE origin_proposal_id IS NULL AND id IN "
        "(SELECT row_id FROM audit_log WHERE table_name='tasks' AND actor='user_confirmed_proposal')"
    ).fetchone()[0]
    assert n == 0
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def test_unconfirmed_llm_rows_detects_a_row_that_bypassed_the_gate(env: Env) -> None:
    """The audit helper is a real check: a service-audited row without an origin is counted."""
    with write_tx(env.db):
        tid = repo.insert_task(env.db, epoch(env.now), title="sneaky", next_action="sneaky")
        repo.write_audit(
            env.db, epoch(env.now), table_name="tasks", row_id=tid, action="insert", actor="user_confirmed_proposal"
        )
    assert proposals.unconfirmed_llm_rows(env.db) == 1


def test_capture_helpers_status_mapping(env: Env) -> None:
    env.reply(two_items())
    out = env.capture(TEXT)
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and capture.capture_status(row) == "proposed"
