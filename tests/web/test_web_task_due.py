"""Direct due-date change (`POST /tasks/{id}/due`), wave 32 (acceptance d2.04).

Why: "move the pricing page review to Thursday and the hiring plan to Monday" was read back by the
assistant and approved with one yes, but the only path was capture -> model -> PROPOSAL, so nothing
moved until the owner accepted it again in the Planner. A date the owner already approved in the
assistant is the owner's own explicit action (like "Add manually" and `/reminders/manual`): it is
written directly, audited as actor `user`, with no model involved."""

from __future__ import annotations

from webhelpers import Site

from momentum.db import repo
from momentum.services import tasks_ops


def _task(site: Site, title: str = "Pricing page review") -> int:
    return tasks_ops.add_task_manually(site.db, title, now=site.now)


def test_due_date_is_written_directly_with_no_model(site: Site) -> None:
    site.app.state.ctx.llm = None
    tid = _task(site)
    resp = site.web.post(f"/tasks/{tid}/due", {"due_date": "2027-01-07"})
    assert resp.status_code == 303
    assert resp.headers.get("x-task-due") == "2027-01-07"
    row = repo.get_task(site.db, tid)
    assert row is not None and row["due_date"] == "2027-01-07"
    assert site.chat_requests() == []
    audit = site.db.execute(
        "SELECT actor, action FROM audit_log WHERE table_name='tasks' AND row_id=?", (tid,)
    ).fetchall()
    assert [tuple(a) for a in audit][-1] == ("user", "update")
    assert site.db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_bad_or_closed_tasks_are_refused_and_nothing_changes(site: Site) -> None:
    tid = _task(site)
    for bad in ("", "tomorrow", "2027-02-30", "2027-1-7"):
        resp = site.web.post(f"/tasks/{tid}/due", {"due_date": bad})
        assert resp.status_code == 303 and "x-task-due" not in resp.headers
    assert repo.get_task(site.db, tid)["due_date"] is None
    resp = site.web.post("/tasks/999999/due", {"due_date": "2027-01-07"})
    assert "x-task-due" not in resp.headers
    tasks_ops.mark_done(site.db, tid, now=site.now)
    resp = site.web.post(f"/tasks/{tid}/due", {"due_date": "2027-01-07"})
    assert "x-task-due" not in resp.headers
    assert repo.get_task(site.db, tid)["due_date"] is None


def test_same_date_twice_is_a_no_op(site: Site) -> None:
    tid = _task(site)
    a = site.web.post(f"/tasks/{tid}/due", {"due_date": "2027-01-07"})
    b = site.web.post(f"/tasks/{tid}/due", {"due_date": "2027-01-07"})
    assert a.headers.get("x-task-due") == b.headers.get("x-task-due") == "2027-01-07"
    n = site.db.execute(
        "SELECT count(*) FROM audit_log WHERE table_name='tasks' AND row_id=? AND action='update'", (tid,)
    )
    assert n.fetchone()[0] == 1
