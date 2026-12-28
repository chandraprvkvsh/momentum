"""Direct reminder add (`POST /reminders/manual`) and the machine-readable capture outcome headers.

Why (fresh-install E2E, D2): with no model configured the Planner could never create a reminder, because the only path
was capture -> model -> proposal. A reminder the owner already approved in the assistant is the owner's own explicit
action (like "Add manually" for a task): it is written directly, audited as actor `user`, with no model involved.
"""

from __future__ import annotations

from webhelpers import TZ, Site, item, parse_reply

from momentum.db import repo


def _reminders(site: Site) -> list[dict[str, object]]:
    return [dict(r) for r in site.db.execute("SELECT * FROM reminders ORDER BY id")]


def test_manual_reminder_writes_one_row_with_the_local_time_and_no_model(site: Site) -> None:
    site.app.state.ctx.llm = None  # a fresh install: no model configured
    resp = site.web.post("/reminders/manual", {"title": "Call the bank", "when": "2026-11-28T16:30"})
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/reminders")
    (rem,) = _reminders(site)
    assert rem["title"] == "Call the bank" and rem["fire_local"] == "2026-11-28T16:30"
    assert rem["class"] == "explicit" and rem["active"] == 1 and rem["origin_proposal_id"] is None
    assert rem["tz"] == TZ
    assert resp.headers.get("x-reminder-id") == str(rem["id"])
    assert site.chat_requests() == []
    audit = site.db.execute("SELECT actor FROM audit_log WHERE table_name='reminders'").fetchall()
    assert [a[0] for a in audit] == ["user"]


def test_manual_reminder_is_idempotent_for_the_same_title_and_time(site: Site) -> None:
    a = site.web.post("/reminders/manual", {"title": "Call the bank", "when": "2026-11-28 16:30"})
    b = site.web.post("/reminders/manual", {"title": "Call the bank", "when": "2026-11-28T16:30"})
    assert a.status_code == b.status_code == 303
    assert len(_reminders(site)) == 1
    assert a.headers["x-reminder-id"] == b.headers["x-reminder-id"]
    site.web.post("/reminders/manual", {"title": "Call the bank", "when": "2026-11-29T16:30"})
    assert len(_reminders(site)) == 2


def test_manual_reminder_refuses_bad_input_and_writes_nothing(site: Site) -> None:
    for data in (
        {"title": "", "when": "2026-11-28T16:30"},
        {"title": "x", "when": "tomorrow"},
        {"title": "x", "when": "2026-13-40T25:99"},
        {"title": "x"},
    ):
        resp = site.web.post("/reminders/manual", data)
        assert resp.status_code == 303 and "x-reminder-id" not in resp.headers
    assert repo.count_reminders(site.db) == 0


def test_manual_reminder_holds_crisis_wording_and_stores_nothing(site: Site) -> None:
    resp = site.web.post("/reminders/manual", {"title": "I want to kill myself", "when": "2026-11-28T16:30"})
    assert resp.status_code == 200 and resp.headers.get("x-capture-outcome") == "held"
    assert repo.count_reminders(site.db) == 0


def test_capture_without_a_model_says_saved_unparsed_no_model_in_headers(site: Site) -> None:
    site.app.state.ctx.llm = None
    resp = site.web.post("/capture", {"text": "ring the vet", "source": "text"})
    assert resp.status_code == 200
    assert resp.headers.get("x-capture-outcome") == "saved-unparsed"
    assert resp.headers.get("x-capture-reason") == "no-model"
    (cap,) = repo.list_captures(site.db)
    assert resp.headers.get("x-capture-id") == str(cap["id"])


def test_capture_model_failure_says_model_error(site: Site) -> None:
    site.reply({"status": 500}, sticky=True)
    resp = site.web.post("/capture", {"text": "ring the vet tomorrow", "source": "text"})
    assert resp.status_code == 200
    assert resp.headers.get("x-capture-outcome") == "saved-unparsed"
    assert resp.headers.get("x-capture-reason") == "model-error"


def test_capture_held_and_proposed_outcomes_are_labelled(site: Site) -> None:
    held = site.web.post("/capture", {"text": "I want to kill myself", "source": "text"})
    assert held.status_code == 200 and held.headers.get("x-capture-outcome") == "held"
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    ok = site.web.post("/capture", {"text": "ring the vet", "source": "text"})
    assert ok.status_code == 303 and ok.headers.get("x-capture-outcome") == "proposed"
