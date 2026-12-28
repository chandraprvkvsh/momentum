"""Capture page: proposals with accept/edit/reject, chips, flags, accept-all, crisis, failure fallback."""

from __future__ import annotations

import re

from webhelpers import Site, add_task, item, parse_reply

from momentum import safety
from momentum.db import repo
from momentum.services import capture, proposals

GATED = ("goals", "projects", "tasks", "time_blocks", "reminders")


def test_capture_page_has_box_source_label_and_ctrl_enter_hook(site: Site) -> None:
    body = site.web.get("/capture").text
    assert "<textarea" in body and 'name="text"' in body and "data-ctrl-enter" in body
    assert 'name="source"' in body and "Ctrl+Enter" in body
    assert 'name="csrf_token"' in body


def test_capture_creates_proposals_only_and_shows_cards(site: Site) -> None:
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet"), item("task", "Buy stamps", "buy stamps")]))
    resp = site.web.post("/capture", {"text": "ring the vet and buy stamps", "source": "text"})
    assert resp.status_code == 303
    page = site.web.follow(resp).text
    assert page.count('class="proposal') >= 2
    for label in ("Accept", "Edit", "Reject", "Accept all"):
        assert label in page
    assert "Ring the vet" in page and "ring the vet" in page
    assert site.count("proposals") == 2 and all(site.count(t) == 0 for t in GATED)


def test_accept_writes_the_row_with_its_origin_and_reject_writes_nothing(site: Site) -> None:
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet"), item("task", "Buy stamps", "buy stamps")]))
    site.web.post_follow("/capture", {"text": "ring the vet and buy stamps", "source": "text"})
    first, second = site.proposals()
    r = site.web.post(f"/proposals/{first['id']}/accept", {"next": "/capture"})
    assert r.status_code == 303
    (task,) = repo.list_tasks(site.db)
    assert task["title"] == "Ring the vet" and task["origin_proposal_id"] == first["id"]
    r = site.web.post(f"/proposals/{second['id']}/reject", {})
    assert r.status_code == 303 and site.count("tasks") == 1
    assert [p["status"] for p in site.proposals()] == ["accepted", "rejected"]
    assert proposals.unconfirmed_llm_rows(site.db) == 0
    again = site.web.post_follow(f"/proposals/{first['id']}/accept", {})
    assert "already" in again.text.lower() and site.count("tasks") == 1


def test_edit_then_accept_marks_edited(site: Site) -> None:
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    page = site.web.post_follow("/capture", {"text": "ring the vet", "source": "text"}).text
    assert 'name="edit_title"' in page
    (p,) = site.proposals()
    site.web.post(
        f"/proposals/{p['id']}/accept", {"edit_title": "Ring the vet about Biscuit", "edit_estimate_min": "20"}
    )
    (task,) = repo.list_tasks(site.db)
    assert task["title"] == "Ring the vet about Biscuit" and task["estimate_min"] == 20
    assert site.proposals()[0]["status"] == "edited"


def test_bad_edit_is_reported_and_nothing_is_written(site: Site) -> None:
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    site.web.post_follow("/capture", {"text": "ring the vet", "source": "text"})
    (p,) = site.proposals()
    resp = site.web.post_follow(f"/proposals/{p['id']}/accept", {"edit_estimate_min": "9999"})
    assert "between 5 and 480" in resp.text
    assert site.count("tasks") == 0 and site.proposals()[0]["status"] == "proposed"


def test_clarification_chips_are_buttons_and_answering_updates_the_proposal(site: Site) -> None:
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    page = site.web.post_follow("/capture", {"text": "ring the vet", "source": "text"}).text
    assert "How long will it take?" in page and "30 min" in page
    (p,) = site.proposals()
    resp = site.web.post(f"/proposals/{p['id']}/answer", {"question_id": "estimate", "chip": "1"})
    assert resp.status_code == 303
    updated = proposals.get_proposal(site.db, p["id"])
    assert updated is not None and updated.payload["estimate_min"] == 30
    bad = site.web.post_follow(f"/proposals/{p['id']}/answer", {"question_id": "estimate", "chip": "99"})
    assert (bad.status_code == 200 and "offered" in bad.text.lower()) or "could not" in bad.text.lower()


def test_blocking_question_blocks_accept_and_the_page_says_why(site: Site) -> None:
    site.reply(parse_reply([item("reminder", "Call Sam", "call sam", when={"type": "date", "date": "2026-12-01"})]))
    page = site.web.post_follow("/capture", {"text": "remind me to call sam", "source": "text"}).text
    (p,) = site.proposals()
    assert "Which day?" in page and "needed before accepting" in page
    assert re.search(r"<button[^>]*disabled[^>]*>\s*Accept\s*</button>", page)
    resp = site.web.post_follow(f"/proposals/{p['id']}/accept", {})
    assert "question" in resp.text.lower() and site.count("reminders") == 0
    site.web.post(f"/proposals/{p['id']}/answer", {"question_id": "when", "chip": "1"})
    updated = proposals.get_proposal(site.db, p["id"])
    assert updated is not None and updated.payload["questions"][0]["answered"] is True


def test_duplicate_flag_disables_accept_all_and_the_server_refuses(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet"), item("task", "Buy stamps", "buy stamps")]))
    page = site.web.post_follow("/capture", {"text": "ring the vet and buy stamps", "source": "text"}).text
    assert "Possible duplicate" in page
    button = re.search(r"<button[^>]*>\s*Accept all\s*</button>", page)
    assert button is not None and "disabled" in button.group(0)
    assert "duplicate" in page.lower()
    batch = site.proposals()[0]["batch_id"]
    before = site.count("tasks")
    resp = site.web.post_follow(f"/batches/{batch}/accept-all", {})
    assert "not allowed" in resp.text.lower() and site.count("tasks") == before


def test_accept_all_enabled_for_a_clean_batch_and_writes_all(site: Site) -> None:
    site.reply(
        parse_reply(
            [
                item("task", "Ring the vet", "ring the vet", estimate_minutes=20),
                item("task", "Buy stamps", "buy stamps", estimate_minutes=10),
            ]
        )
    )
    page = site.web.post_follow("/capture", {"text": "ring the vet and buy stamps", "source": "text"}).text
    button = re.search(r"<button[^>]*>\s*Accept all\s*</button>", page)
    assert button is not None and "disabled" not in button.group(0)
    batch = site.proposals()[0]["batch_id"]
    site.web.post(f"/batches/{batch}/accept-all", {})
    assert site.count("tasks") == 2


def test_pasted_text_is_flagged_and_blocks_accept_all(site: Site) -> None:
    text = "Dear team,\n" + "ring the vet. " * 200
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet", estimate_minutes=20)]))
    page = site.web.post_follow("/capture", {"text": text, "source": "text"}).text
    assert "pasted" in page.lower()
    button = re.search(r"<button[^>]*>\s*Accept all\s*</button>", page)
    assert button is None or "disabled" in button.group(0)


def test_crisis_shows_only_the_fixed_supportive_copy(site: Site) -> None:
    secret_words = "UNIQUECRISIS42 I want to kill myself"
    resp = site.web.post("/capture", {"text": secret_words, "source": "text"})
    assert resp.status_code == 200
    body = resp.text
    assert safety.crisis_copy("US").text in body.replace("&#39;", "'").replace("&amp;", "&") or "988" in body
    assert "UNIQUECRISIS42" not in body and "kill myself" not in body
    assert "<textarea" not in body and "Accept" not in body and "proposal" not in body.lower().replace("proposals", "")
    assert site.count("proposals") == 0 and site.chat_requests() == []
    row = repo.list_captures(site.db)[0]
    assert capture.capture_status(row) == "safety_hold"
    assert "UNIQUECRISIS42" not in str([tuple(r) for r in site.db.execute("SELECT * FROM captures")])


def test_model_crisis_signal_is_handled_the_same_way(site: Site) -> None:
    site.reply(parse_reply(safety="crisis"))
    body = site.web.post("/capture", {"text": "UNIQUEBENIGN77 ring the vet", "source": "text"}).text
    assert "988" in body and "UNIQUEBENIGN77" not in body and site.count("proposals") == 0


def test_failure_shows_fallback_copy_with_try_again_and_add_manually(site: Site) -> None:
    site.reply({"status": 500}, sticky=True)
    resp = site.web.post("/capture", {"text": "ring the vet tomorrow", "source": "text"})
    assert resp.status_code == 200
    body = resp.text
    assert "Saved. Couldn&#39;t structure it." in body or "Saved. Couldn't structure it." in body
    assert "Try again" in body and "Add manually" in body
    (cap,) = repo.list_captures(site.db)
    assert cap["status"] == "failed"
    site.ctl.reset()
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    retried = site.web.post_follow(f"/capture/{cap['id']}/retry", {})
    assert "Ring the vet" in retried.text and site.count("proposals") == 1


def test_add_manually_creates_a_user_task_without_the_llm(site: Site) -> None:
    site.reply({"status": 500}, sticky=True)
    site.web.post("/capture", {"text": "ring the vet tomorrow", "source": "text"})
    (cap,) = repo.list_captures(site.db)
    form = site.web.get(f"/capture/manual?capture={cap['id']}").text
    assert 'name="title"' in form and "ring the vet tomorrow" in form
    resp = site.web.post("/capture/manual", {"title": "Ring the vet", "estimate_min": "15"})
    assert resp.status_code == 303
    (task,) = repo.list_tasks(site.db)
    assert task["title"] == "Ring the vet" and task["origin_proposal_id"] is None and task["estimate_min"] == 15
    empty = site.web.post_follow("/capture/manual", {"title": "  "})
    assert "title" in empty.text.lower() and site.count("tasks") == 1


def test_empty_text_and_oversize_text_are_refused_with_a_message(site: Site) -> None:
    for text in ("", "   ", "x" * 8001):
        resp = site.web.post_follow("/capture", {"text": text, "source": "text"})
        assert resp.status_code == 200 and "capture" in resp.text.lower()
    assert site.count("captures") == 0


def test_oversize_text_is_told_it_is_too_long(site: Site) -> None:
    page = site.web.post_follow("/capture", {"text": "x" * 8001, "source": "text"}).text
    assert "too long" in page and "Write something" not in page


def test_manual_add_with_a_bad_due_date_is_refused_and_pages_still_open(site: Site) -> None:
    resp = site.web.post_follow("/capture/manual", {"title": "Ring the vet", "due_date": "tomorrow"})
    assert "A due date looks like" in resp.text and site.count("tasks") == 0
    assert site.web.get("/").status_code == 200 and site.web.get("/plan").status_code == 200


def test_no_llm_configured_still_offers_manual_add(site: Site) -> None:
    site.app.state.ctx.llm = None
    resp = site.web.post("/capture", {"text": "ring the vet", "source": "text"})
    assert resp.status_code == 200 and "Add manually" in resp.text and "endpoint" in resp.text.lower()
    assert site.count("proposals") == 0


def test_context_capture_is_a_proposal_too(site: Site) -> None:
    site.reply(
        {
            "updates": [
                {"section": "routines", "text": "I walk the dog at 07:00.", "source_quote": "walk the dog at 07:00"}
            ],
            "questions": [],
        }
    )
    page = site.web.post_follow("/context/intake", {"text": "I walk the dog at 07:00 every day", "source": "text"}).text
    assert "routines" in page.lower() and site.count("context_sections") == 0
    (p,) = site.proposals(kind="context_update")
    site.web.post(f"/proposals/{p['id']}/accept", {})
    assert site.count("context_sections") == 1


def test_manual_add_takes_a_priority_and_refuses_one_out_of_range(site: Site) -> None:
    """Wave 27: the assistant's quick add sends the owner's 'high priority' / 'p1' as priority 1..3."""
    assert (
        site.web.post(
            "/capture/manual", {"title": "Review pricing", "priority": "1", "due_date": "2026-12-24"}
        ).status_code
        == 303
    )
    assert site.web.post("/capture/manual", {"title": "Clean inbox"}).status_code == 303
    by = {t["title"]: t for t in repo.list_tasks(site.db)}
    assert by["Review pricing"]["priority"] == 1 and by["Review pricing"]["due_date"] == "2026-12-24"
    assert by["Clean inbox"]["priority"] == 2
    site.web.post_follow("/capture/manual", {"title": "Bad", "priority": "7"})
    site.web.post_follow("/capture/manual", {"title": "Worse", "priority": "high"})
    assert site.count("tasks") == 2
