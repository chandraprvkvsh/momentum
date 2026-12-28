"""Machine-readable ids on the two owner-authored writes the assistant makes (wave 12b, F8 and F10).

Why: the assistant's quick "add task" answered `task_id: null` because it looked the new row up by its title in a
read-only copy of the database (the Planner cleans the title, and a sandboxed or delayed read misses it). Like
`X-Reminder-Id` on `/reminders/manual`, a successful `/capture/manual` now says which task it created (`X-Task-Id`)
and a successful `/balance/log` which entry (`X-Balance-Log-Id`). Refused input carries no id. The headers hold an
integer only.
"""

from __future__ import annotations

from webhelpers import Site


def test_manual_task_returns_its_id(site: Site) -> None:
    resp = site.web.post("/capture/manual", {"title": "  Ring   the vet ", "estimate_min": "15"})
    assert resp.status_code == 303
    (row,) = site.db.execute("SELECT id, title FROM tasks").fetchall()
    assert resp.headers.get("x-task-id") == str(row["id"])


def test_refused_manual_task_has_no_id(site: Site) -> None:
    resp = site.web.post("/capture/manual", {"title": "   "})
    assert resp.status_code == 303
    assert "x-task-id" not in resp.headers
    assert site.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_quick_log_returns_its_id(site: Site) -> None:
    resp = site.web.post("/balance/log", {"kind": "deep_work", "date": "2026-11-25", "minutes": "90"})
    assert resp.status_code == 303
    (row,) = site.db.execute("SELECT id, kind, minutes FROM balance_log").fetchall()
    assert (row["kind"], row["minutes"]) == ("deep_work", 90)
    assert resp.headers.get("x-balance-log-id") == str(row["id"])


def test_refused_quick_log_has_no_id(site: Site) -> None:
    resp = site.web.post("/balance/log", {"kind": "deep_work", "date": "2026-11-25", "minutes": "0"})
    assert resp.status_code == 303
    assert "x-balance-log-id" not in resp.headers
