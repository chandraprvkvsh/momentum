"""P9 and P10 web: What matters today, Explain, Not today, Plan my day, Plan it, goal progress, security."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from webhelpers import BANNED, ORIGIN, Site, add_block, add_task, epoch, seed_availability, text_of

from momentum.db import repo
from momentum.db.connection import write_tx

NEW_POSTS = ["/today/explain", "/plan/today", "/tasks/1/not-today", "/tasks/1/plan-it"]
SCRIPT = "<script>alert(1)</script>"


def tables(site: Site) -> dict[str, list[tuple[object, ...]]]:
    names = [
        r[0]
        for r in site.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%' AND name NOT IN ('settings')"
        )
    ]
    return {n: [tuple(r) for r in site.db.execute(f"SELECT * FROM {n} ORDER BY rowid")] for n in names}  # noqa: S608


def seed_today(site: Site) -> dict[str, int]:
    ids = {
        "invoice": add_task(site.db, f"Pay the invoice {SCRIPT}", estimate_min=10, priority=1, due_date="2026-11-27"),
        "report": add_task(site.db, "Write the report", estimate_min=60, due_date="2026-11-28"),
        "herbs": add_task(site.db, "Water the herbs", estimate_min=10, priority=3),
    }
    return ids


# ------------------------------------------------------------------ Today


def test_today_shows_what_matters_with_reason_chips_and_no_model_call(site: Site) -> None:
    ids = seed_today(site)
    resp = site.web.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "What matters today" in html
    text = text_of(html)
    assert "due today" in text and "high priority" in text and "due tomorrow" in text and "normal priority" in text
    assert f'action="/tasks/{ids["invoice"]}/not-today"' in html and f'action="/tasks/{ids["invoice"]}/plan-it"' in html
    assert 'action="/plan/today"' in html and 'action="/today/explain"' in html
    assert site.chat_requests() == [], "opening Today never calls the model"
    assert site.count("llm_calls") == 0


def test_today_order_is_the_codes_order_and_titles_are_escaped(site: Site) -> None:
    ids = seed_today(site)
    html = site.web.get("/").text
    section = html[html.index("What matters today") : html.index("Planned and due")]
    assert section.index("Pay the invoice") < section.index("Write the report") < section.index("Water the herbs")
    assert SCRIPT not in html and "&lt;script&gt;" in html
    assert ids


def test_today_copy_is_neutral_with_a_full_page_of_data(site: Site) -> None:
    seed_today(site)
    gid = repo.insert_goal(site.db, epoch(site.now) - 40 * 86400, statement="Learn to swim")
    pid = repo.insert_project(site.db, epoch(site.now), goal_id=gid, title="Lessons")
    add_task(site.db, "Find the pool timetable", project_id=pid, estimate_min=10)
    for path in ("/", "/goals", "/plan"):
        text = text_of(site.web.get(path).text).lower()
        for word in BANNED:
            assert not re.search(rf"\b{re.escape(word)}\b", text), (path, word)
        assert not re.search(r"\b(scores?|streaks?|points|leaderboard)\b", text), path
    assert "goal untouched 5 weeks" in text_of(site.web.get("/").text)


def test_an_empty_day_says_so(site: Site) -> None:
    html = site.web.get("/").text
    assert "What matters today" in html and "Nothing is planned for today." in html


def test_pinned_items_show_their_time_first(site: Site) -> None:
    ids = seed_today(site)
    add_block(
        site.db, ids["herbs"], site.now + timedelta(hours=3), site.now + timedelta(hours=4), title="Water the herbs"
    )
    html = site.web.get("/").text
    section = html[html.index("What matters today") : html.index("Planned and due")]
    assert section.index("Water the herbs") < section.index("Pay the invoice")
    assert "planned at 13:00" in text_of(section)


# ------------------------------------------------------------------ Explain


def test_explain_calls_the_model_once_and_shows_its_checked_reason(site: Site) -> None:
    ids = seed_today(site)
    site.reply({"top": [ids["herbs"], ids["invoice"]], "reason": "Both have a priority <i>noted</i>."})
    resp = site.web.post("/today/explain")
    assert resp.status_code == 303
    html = site.web.follow(resp).text
    section = html[html.index("What matters today") : html.index("Planned and due")]
    assert section.index("Water the herbs") < section.index("Pay the invoice")
    assert "Both have a priority &lt;i&gt;noted&lt;/i&gt;." in section and "<i>noted</i>" not in html
    assert len(site.chat_requests()) == 1
    site.web.get("/")
    assert len(site.chat_requests()) == 1, "only the Explain click calls the model"


def test_explain_with_an_invalid_reply_keeps_the_code_order(site: Site) -> None:
    ids = seed_today(site)
    site.reply({"top": [9999], "reason": "x"})
    html = site.web.post_follow("/today/explain").text
    section = html[html.index("What matters today") : html.index("Planned and due")]
    assert section.index("Pay the invoice") < section.index("Write the report") < section.index("Water the herbs")
    assert ids


def test_explain_without_an_endpoint_makes_no_request_and_says_so(site: Site) -> None:
    seed_today(site)
    site.app.state.ctx.llm = None
    html = site.web.post_follow("/today/explain").text
    assert "No assistant endpoint is set up" in html and site.chat_requests() == []


def test_explain_on_a_crisis_title_shows_only_the_fixed_support_copy(site: Site) -> None:
    add_task(site.db, "I want to end my life")
    add_task(site.db, "Water the herbs")
    resp = site.web.post("/today/explain")
    assert resp.status_code == 200 and "end my life" not in resp.text
    assert site.chat_requests() == []


# ------------------------------------------------------------------ Not today, Plan it


def test_not_today_removes_the_item_and_records_one_user_event(site: Site) -> None:
    ids = seed_today(site)
    html = site.web.post_follow(f"/tasks/{ids['invoice']}/not-today").text
    section = html[html.index("What matters today") : html.index("Planned and due")]
    assert "Pay the invoice" not in section and "Write the report" in section
    events = repo.list_task_events(site.db, task_id=ids["invoice"])
    assert [(e["event"], e["actor"]) for e in events] == [("deferred", "user")]
    assert (
        repo.get_task(site.db, ids["invoice"])["status"] == "active"
        and repo.get_task(site.db, ids["invoice"])["due_date"] == "2026-11-27"
    )


def test_not_today_on_a_missing_or_finished_task_changes_nothing(site: Site) -> None:
    done = add_task(site.db, "Finished", status="done")
    before = tables(site)
    for tid in (4242, done):
        resp = site.web.post(f"/tasks/{tid}/not-today")
        assert resp.status_code == 303
    assert tables(site) == before


def test_plan_it_proposes_one_block_for_that_task_only(site: Site) -> None:
    seed_availability(site)
    ids = seed_today(site)
    resp = site.web.post(f"/tasks/{ids['invoice']}/plan-it")
    assert resp.status_code == 303 and resp.headers["location"].startswith("/plan?batch=")
    html = site.web.follow(resp).text
    assert (
        "Proposed additions" in html
        and "Pay the invoice" in html
        and "Write the report" not in html.split("The next seven days")[0]
    )
    props = site.proposals()
    assert [p["kind"] for p in props] == ["time_block"] and props[0]["target_id"] == ids["invoice"]
    assert site.count("time_blocks") == 0


def test_plan_it_refuses_a_task_that_is_not_in_todays_list(site: Site) -> None:
    seed_availability(site)
    pre = add_task(site.db, "Gather the receipts")
    dep = add_task(site.db, "File the expenses", priority=1)
    repo.add_task_dep(site.db, dep, pre)
    resp = site.web.post(f"/tasks/{dep}/plan-it")
    assert resp.status_code == 303 and "/plan?batch" not in resp.headers["location"]
    assert site.proposals() == []
    assert "not in today" in site.web.follow(resp).text.lower()
    assert site.web.post("/tasks/9999/plan-it").status_code == 303 and site.proposals() == []


# ------------------------------------------------------------------ Plan my day


def test_plan_my_day_is_one_batch_nothing_commits_until_accept(site: Site) -> None:
    seed_availability(site)
    add_block(
        site.db, None, site.now + timedelta(hours=1), site.now + timedelta(hours=3), title="Meeting", kind="fixed"
    )
    for n in range(1, 4):
        add_task(site.db, f"Errand {n}", estimate_min=60, due_date="2026-11-27")
    before_blocks = tables(site)["time_blocks"]
    resp = site.web.post("/plan/today")
    assert resp.status_code == 303 and resp.headers["location"].startswith("/plan?batch=")
    html = site.web.follow(resp).text
    assert "Proposed additions" in html and "Nothing is scheduled until you accept" in html
    assert tables(site)["time_blocks"] == before_blocks
    batches = {p["batch_id"] for p in site.proposals()}
    assert len(batches) == 1 and {p["status"] for p in site.proposals()} == {"proposed"}
    assert "Could not place" in html or len(site.proposals()) == 3
    batch = batches.pop()
    accepted = site.web.post_follow(f"/batches/{batch}/accept-all")
    assert accepted.status_code == 200
    assert site.count("time_blocks") == len(before_blocks) + len(site.proposals(status="accepted"))


def test_plan_my_day_with_nothing_to_plan_says_so(site: Site) -> None:
    seed_availability(site)
    html = site.web.post_follow("/plan/today").text
    assert "Nothing to add" in html and site.proposals() == []


def test_plan_my_day_shows_unplaced_reasons(site: Site) -> None:
    seed_availability(site, "08:00", "10:30")
    add_task(site.db, "Huge job", estimate_min=240, due_date="2026-11-27")
    html = site.web.post_follow("/plan/today").text
    assert "Could not place" in html and "Huge job" in html and "needs 5.2 h" in html


# ------------------------------------------------------------------ goals


def test_goals_page_shows_exact_progress_facts_escaped(site: Site) -> None:
    now_s = epoch(site.now)
    with write_tx(site.db):
        gid = repo.insert_goal(site.db, now_s - 10 * 86400, statement=f"Walk 5 km {SCRIPT}", target_date="2026-12-07")
        pid = repo.insert_project(site.db, now_s, goal_id=gid, title="Weekly walks")
    add_task(site.db, "Walk to the shop", project_id=pid, estimate_min=60)
    add_task(site.db, "Walk to the park", project_id=pid, estimate_min=60)
    done = add_task(site.db, "Walk to the corner", project_id=pid, estimate_min=20)
    with write_tx(site.db):
        repo.update_row(site.db, "tasks", done, {"status": "done", "completed_utc": now_s - 86400}, now_utc=now_s)
        repo.add_task_event(site.db, done, "done", "user", now_s - 86400, {})
    html = site.web.get("/goals").text
    text = text_of(html)
    assert "1 done, 2 to do, 0 for someday" in text
    assert "Last activity 2026-11-26 (1 day ago)." in text
    assert "Time to 2026-12-07: 2.6 h needed, 55 h available over 11 days: fits" in text
    assert "Next step: Walk to the shop" in text
    assert SCRIPT not in html and "&lt;script&gt;" in html
    assert not re.search(r"\d\s?%", text)


def test_goals_page_without_goals_still_works(site: Site) -> None:
    assert "No goals yet" in site.web.get("/goals").text


# ------------------------------------------------------------------ security of the new routes


@pytest.mark.parametrize("path", NEW_POSTS)
def test_new_routes_need_the_csrf_token_and_a_good_origin(site: Site, path: str) -> None:
    seed_availability(site)
    seed_today(site)
    before = tables(site)
    assert site.web.post(path, {}, csrf=False).status_code == 403
    assert site.web.post(path, {}, csrf="not-the-token").status_code == 403
    for origin in ("http://evil.example", "null", "", None):
        assert site.web.post(path, {}, origin=origin).status_code == 403, origin
    assert tables(site) == before and site.chat_requests() == [], "refused requests change nothing and call nothing"
    assert ORIGIN
    assert site.web.post(path, {}, origin="http://localhost:8765").status_code in (303, 200)


def test_new_routes_only_answer_post(site: Site) -> None:
    for path in NEW_POSTS:
        assert site.web.get(path).status_code in (404, 405), path


def test_non_numeric_ids_are_rejected_not_executed(site: Site) -> None:
    before = tables(site)
    for path in ("/tasks/abc/not-today", "/tasks/1;DROP/plan-it", "/tasks/-1/not-today"):
        assert site.web.post(path).status_code in (303, 404, 422), path
    assert tables(site) == before
