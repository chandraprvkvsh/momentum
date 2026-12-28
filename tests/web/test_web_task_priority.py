"""The owner's own priority change (`POST /tasks/{id}/priority`), wave 40.

Why (tasks E2E, 2026-12-23): "make the pitch deck high priority" had nowhere to go: the Planner had no route that
edits a task's priority, so the assistant's model thought aloud for 49 seconds and changed nothing. Like the manual
add, this is the owner's explicit action: written directly, no model, audited as actor `user`. 1 high, 2 normal, 3 low.
"""

from __future__ import annotations

import pytest
from webhelpers import Site


def _task(site: Site, title: str = "Finish the pitch deck") -> int:
    resp = site.web.post("/capture/manual", {"title": title, "estimate_min": "30"})
    return int(resp.headers["x-task-id"])


@pytest.mark.parametrize("priority", [1, 2, 3])
def test_priority_is_written_directly_without_a_model(site: Site, priority: int) -> None:
    site.app.state.ctx.llm = None
    tid = _task(site)
    before = site.db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    resp = site.web.post(f"/tasks/{tid}/priority", {"priority": str(priority)})
    assert resp.status_code == 303
    assert resp.headers.get("x-task-priority") == str(priority)
    assert site.db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()[0] == priority
    assert site.chat_requests() == []
    rows = site.db.execute(
        "SELECT actor FROM audit_log WHERE table_name='tasks' AND action='update' AND row_id=?", (tid,)
    ).fetchall()
    assert [r[0] for r in rows] == (["user"] if priority != before else [])


@pytest.mark.parametrize("bad", ["", "0", "4", "high", "-1", "1.5", "1; DROP TABLE tasks"])
def test_a_bad_priority_changes_nothing(site: Site, bad: str) -> None:
    tid = _task(site)
    resp = site.web.post(f"/tasks/{tid}/priority", {"priority": bad})
    assert resp.status_code == 303 and "x-task-priority" not in resp.headers
    assert site.db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()[0] == 2


def test_an_unknown_or_finished_task_changes_nothing(site: Site) -> None:
    resp = site.web.post("/tasks/999/priority", {"priority": "1"})
    assert resp.status_code == 303 and "x-task-priority" not in resp.headers
    tid = _task(site)
    site.web.post(f"/tasks/{tid}/done", {})
    resp = site.web.post(f"/tasks/{tid}/priority", {"priority": "1"})
    assert resp.status_code == 303 and "x-task-priority" not in resp.headers
    assert site.db.execute("SELECT priority FROM tasks WHERE id=?", (tid,)).fetchone()[0] == 2
