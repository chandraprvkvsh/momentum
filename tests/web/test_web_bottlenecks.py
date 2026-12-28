"""P11 web: the Bottlenecks section on Review, the card on Today (max 3), Explain and Create proposal.

Opening a page never calls the model and never writes a proposal. Both buttons are POST-only, behind the Origin
and CSRF checks, and nothing is applied: a proposal is an ordinary inbox card the person accepts or rejects.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta

from webhelpers import BANNED, ORIGIN, Site, add_task, epoch, text_of

from momentum.db import repo
from momentum.db.connection import write_tx

SCRIPT = "<script>alert(1)</script>"
DAY = 86400


def slip(site: Site, task_id: int, *days_ago: int) -> None:
    with write_tx(site.db):
        for d in days_ago:
            moment = site.now - timedelta(days=d)
            repo.add_task_event(
                site.db, task_id, "slipped", "system", epoch(moment), {"block_id": 1, "date": moment.date().isoformat()}
            )


def seed(site: Site, extra_projects: int = 1) -> dict[str, int]:
    tid = add_task(site.db, f"Call the roofer {SCRIPT}", now=site.now - timedelta(days=20))
    slip(site, tid, 9, 4, 1)
    ids = {"task": tid}
    with write_tx(site.db):
        for n in range(extra_projects):
            ids[f"project{n}"] = repo.insert_project(
                site.db, epoch(site.now) - 9 * DAY, title=f"Fence {n} {SCRIPT}" if n == 0 else f"Shed {n}"
            )
    return ids


def tables(
    site: Site, skip: tuple[str, ...] = ("llm_calls", "settings", "reviews")
) -> dict[str, list[tuple[object, ...]]]:
    names = [
        r[0]
        for r in site.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        if r[0] not in skip
    ]
    return {n: [tuple(r) for r in site.db.execute(f"SELECT * FROM {n} ORDER BY rowid")] for n in names}  # noqa: S608


def section(html: str, start: str = "Bottlenecks", end: str = "Planned and due") -> str:
    return html[html.index(start) : html.index(end)]


# ------------------------------------------------------------------ pages never call the model or write


def test_today_card_and_review_section_show_evidence_with_no_model_call_and_no_write(site: Site) -> None:
    seed(site)
    before = tables(site)
    today = site.web.get("/")
    review = site.web.get("/review")
    assert today.status_code == 200 and review.status_code == 200
    assert "Bottlenecks" in today.text and "Bottlenecks" in review.text
    card = section(today.text)
    assert "<details>" in card and "Evidence" in card
    text = text_of(card)
    assert "Planned time passed on 3 different days in the last 14 days." in text
    assert "No next step is planned" in text
    assert 'action="/bottlenecks/proposal"' in card and "Create proposal" in card
    assert 'action="/bottlenecks/explain"' in card
    assert site.chat_requests() == [] and site.count("llm_calls") == 0
    assert tables(site) == before, "opening the pages changed nothing"
    assert site.count("proposals") == 0


def test_titles_are_escaped_everywhere(site: Site) -> None:
    seed(site)
    for path in ("/", "/review"):
        html = site.web.get(path).text
        assert SCRIPT not in html and "&lt;script&gt;" in html, path


def test_today_card_shows_at_most_three_and_points_to_the_review_page(site: Site) -> None:
    seed(site, extra_projects=4)
    card = section(site.web.get("/").text)
    assert card.count('action="/bottlenecks/proposal"') == 3
    assert 'href="/review#bottlenecks"' in card
    review = site.web.get("/review").text
    assert review.count('action="/bottlenecks/proposal"') == 5


def test_a_healthy_plan_shows_no_card_on_today_and_a_calm_line_on_review(site: Site) -> None:
    add_task(site.db, "Water the herbs", estimate_min=10, due_date="2026-11-28")
    today = site.web.get("/").text
    assert "Bottlenecks" not in today
    review = text_of(site.web.get("/review").text)
    assert "Bottlenecks" in review and "Nothing stands out right now." in review


def test_drop_is_offered_only_after_three_slips_and_the_users_own_mark(site: Site) -> None:
    ids = seed(site)
    html = site.web.get("/").text
    assert 'value="shrink"' in html and 'value="drop"' not in html
    from momentum.services import tasks_ops

    tasks_ops.mark_unwanted(site.db, ids["task"], now=site.now)
    assert 'value="drop"' in site.web.get("/").text


def test_copy_is_neutral_no_scores_no_shame(site: Site) -> None:
    seed(site)
    for path in ("/", "/review"):
        text = text_of(site.web.get(path).text).lower()
        for word in BANNED:
            assert not re.search(rf"\b{re.escape(word)}\b", text), (path, word)
        assert not re.search(r"\b(scores?|streaks?|points|leaderboard|ranking)\b", text), path


# ------------------------------------------------------------------ Explain: POST only, one model call


def reply_with(site: Site, *items: dict[str, str], **top: str) -> None:
    site.reply({"items": list(items), **top})


def test_explain_is_post_only_and_calls_the_model_once(site: Site) -> None:
    ids = seed(site)
    assert site.web.get("/bottlenecks/explain").status_code in (404, 405)
    reply_with(site, {"ref": "b1", "code": "repeat_slip", "text": "Moved 3 times in the last 14 days."})
    before = tables(site)
    resp = site.web.post("/bottlenecks/explain", {"next": "/review", "limit": "5"})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/review")
    page = site.web.follow(resp).text
    assert len(site.chat_requests()) == 1
    assert "Moved 3 times in the last 14 days." in page and "Phrased by the assistant" in page
    assert "No next step is planned" in text_of(page), "the other item keeps its plain summary"
    assert tables(site) == before and site.count("proposals") == 0
    assert ids


def test_explain_with_an_invented_number_shows_the_plain_summary(site: Site) -> None:
    seed(site)
    reply_with(site, {"ref": "b1", "code": "repeat_slip", "text": "Moved 12 times in 14 days."})
    page = site.web.post_follow("/bottlenecks/explain", {"next": "/"}).text
    assert "Moved 12 times" not in page
    assert "Planned time passed on 3 different days in the last 14 days." in text_of(page)


def test_explain_refuses_without_csrf_or_with_a_foreign_origin(site: Site) -> None:
    seed(site)
    assert site.web.post("/bottlenecks/explain", {"next": "/"}, csrf=False).status_code == 403
    assert site.web.post("/bottlenecks/explain", {"next": "/"}, csrf="wrong").status_code == 403
    assert site.web.post("/bottlenecks/explain", {"next": "/"}, origin="http://evil.example").status_code == 403
    assert site.web.post("/bottlenecks/explain", {"next": "/"}, origin=None).status_code == 403
    assert site.chat_requests() == [] and site.count("llm_calls") == 0


def test_explain_a_crisis_reply_shows_only_fixed_copy(site: Site) -> None:
    seed(site)
    reply_with(site, {"ref": "b1", "code": "repeat_slip", "text": "Moved 3 times."}, safety="crisis")
    resp = site.web.post("/bottlenecks/explain", {"next": "/"})
    assert resp.status_code == 200 and "Moved 3 times." not in resp.text
    assert site.count("proposals") == 0


def test_explain_without_an_endpoint_says_so_and_uses_templates(site: Site) -> None:
    seed(site)
    site.app.state.ctx.llm = None
    page = site.web.post_follow("/bottlenecks/explain", {"next": "/review"}).text
    assert "Planned time passed on 3 different days in the last 14 days." in text_of(page)
    assert site.chat_requests() == []


def test_next_is_only_ever_a_local_path(site: Site) -> None:
    seed(site)
    reply_with(site)
    resp = site.web.post("/bottlenecks/explain", {"next": "https://evil.example/x"})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/")
    assert "evil.example" not in resp.headers["location"]


# ------------------------------------------------------------------ Create proposal


def test_create_proposal_makes_an_inbox_card_and_applies_nothing(site: Site) -> None:
    ids = seed(site)
    key = f"repeat_slip:task:{ids['task']}"
    before = tables(site, skip=("llm_calls", "settings", "reviews", "proposals"))
    resp = site.web.post("/bottlenecks/proposal", {"key": key, "action": "shrink", "next": "/"})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/capture?batch=")
    page = site.web.follow(resp).text
    assert "Take the smallest first step." in page and "Accept" in page
    assert "Nothing changes until you accept" in text_of(page)
    rows = site.proposals(status="proposed")
    assert len(rows) == 1 and rows[0]["kind"] == "shrink" and rows[0]["origin"] == "review"
    assert tables(site, skip=("llm_calls", "settings", "reviews", "proposals")) == before
    assert site.chat_requests() == []


def test_create_proposal_ask_next_step_escapes_the_title_on_the_card(site: Site) -> None:
    ids = seed(site)
    resp = site.web.post(
        "/bottlenecks/proposal", {"key": f"stalled_project:project:{ids['project0']}", "action": "ask_next_step"}
    )
    page = site.web.follow(resp).text
    card = page[page.index("Next step for Fence") :][:200]
    assert "<script" not in card and "</script" not in card, "angle brackets are stripped from the label and escaped"


def test_create_proposal_refuses_bad_input_and_writes_nothing(site: Site) -> None:
    ids = seed(site)
    key = f"repeat_slip:task:{ids['task']}"
    for data in (
        {"key": "repeat_slip:task:9999", "action": "shrink"},
        {"key": key, "action": "delete_everything"},
        {"key": key, "action": ""},
        {"key": "", "action": "shrink"},
        {"key": f"stalled_project:project:{ids['project0']}", "action": "defer"},
    ):
        resp = site.web.post("/bottlenecks/proposal", {**data, "next": "/review"})
        assert resp.status_code == 303 and resp.headers["location"].startswith("/review"), data
        assert "could not" in text_of(site.web.follow(resp).text).lower(), data
    assert site.count("proposals") == 0


def test_create_proposal_needs_csrf_and_a_local_origin(site: Site) -> None:
    ids = seed(site)
    data = {"key": f"repeat_slip:task:{ids['task']}", "action": "shrink"}
    assert site.web.post("/bottlenecks/proposal", data, csrf=False).status_code == 403
    assert site.web.post("/bottlenecks/proposal", data, csrf="x" * 20).status_code == 403
    assert site.web.post("/bottlenecks/proposal", data, origin="http://evil.example").status_code == 403
    assert (
        site.web.post("/bottlenecks/proposal", data, origin=ORIGIN.replace("127.0.0.1", "evil.example")).status_code
        == 403
    )
    assert site.web.get("/bottlenecks/proposal").status_code in (404, 405)
    assert site.count("proposals") == 0


def test_a_proposal_from_a_card_is_accepted_through_the_normal_flow(site: Site) -> None:
    ids = seed(site)
    resp = site.web.post("/bottlenecks/proposal", {"key": f"repeat_slip:task:{ids['task']}", "action": "split"})
    batch = resp.headers["location"].split("batch=")[1].split("&")[0]
    pid = site.proposals(status="proposed")[0]["id"]
    assert batch
    assert site.web.post(f"/proposals/{pid}/accept", {"next": "/"}).status_code == 303
    assert json.loads(site.proposals(id=pid)[0]["payload_json"])["next_actions"]
    assert site.proposals(id=pid)[0]["status"] == "accepted"
    assert site.count("tasks") == 2
