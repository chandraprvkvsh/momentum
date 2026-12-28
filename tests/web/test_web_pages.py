"""Every page renders, and the page actions go through the services (Today, Plan, Goals, Reminders, Review)."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import pytest
from webhelpers import BANNED, PAGES, TZ, Site, add_block, add_reminder, add_task, epoch, seed_availability, text_of

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import context, proposals, tasks_ops
from momentum.web.core import safe_next

DAEMON_BEAT = "daemon_heartbeat_utc"


def beat(site: Site) -> None:
    with write_tx(site.db):
        repo.set_setting(site.db, DAEMON_BEAT, epoch(site.now), epoch(site.now))


@pytest.mark.parametrize("path", PAGES)
def test_each_page_renders_empty_and_has_landmarks(site: Site, path: str) -> None:
    resp = site.web.get(path)
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/html")
    body = resp.text
    assert "<html lang=" in body and "<title>" in body and "<main" in body and "<nav" in body
    assert 'name="viewport"' in body and "prefers-color-scheme" not in body  # the CSS lives in app.css
    assert body.count("<h1") == 1


def test_unknown_page_is_a_plain_404_with_headers(site: Site) -> None:
    resp = site.web.get("/does-not-exist")
    assert resp.status_code == 404 and "content-security-policy" in resp.headers


def test_css_supports_light_dark_zoom_and_focus() -> None:
    from pathlib import Path

    static = Path(__file__).resolve().parents[2] / "src/momentum/web/static"
    css = (static / "suite-tokens.css").read_text() + (static / "app.css").read_text()
    assert "prefers-color-scheme: dark" in css and "prefers-reduced-motion" in css and ":focus-visible" in css
    assert "@import" not in css and "url(http" not in css


# ------------------------------------------------------------------ Today


def seed_today(site: Site) -> dict[str, int]:
    t1 = add_task(site.db, "Write the report", estimate_min=60)
    t2 = add_task(site.db, "Water the plants", estimate_min=15)
    b1 = add_block(site.db, t1, site.now + timedelta(hours=1), site.now + timedelta(hours=2), title="Write the report")
    _rid, iid = add_reminder(site.db, "Take the pills", site.now + timedelta(hours=3))
    return {"t1": t1, "t2": t2, "b1": b1, "iid": iid}


def test_today_shows_blocks_load_against_cap_next_reminder_and_restraint_line(site: Site) -> None:
    ids = seed_today(site)
    beat(site)
    body = site.web.get("/").text
    assert "Write the report" in body
    assert re.search(r"60\s*(min)?\s*of\s*300\s*min", text_of(body)), text_of(body)[:800]
    assert "<meter" in body
    assert "Take the pills" in body and "Next reminder" in body
    assert "restraint" in body.lower() or "Nothing else is asked" in body
    assert f"/tasks/{ids['t1']}/done" in body and "Took about" in body
    assert "Reschedule" in body and "Snooze" in body
    assert "daemon" not in text_of(body).lower() or "not running" not in body.lower()


def test_restraint_line_says_more_is_hidden_without_pressure(site: Site) -> None:
    for i in range(8):
        add_task(site.db, f"Item number {i}", due_date="2026-11-27")
    body = text_of(site.web.get("/").text)
    assert re.search(r"Showing 5 of 8", body) and "Nothing else is asked of you today" in body


def test_daemon_banner_only_when_heartbeat_is_stale(site: Site) -> None:
    assert "Reminders are not running" in site.web.get("/").text
    beat(site)
    assert "Reminders are not running" not in site.web.get("/").text
    site.clock.advance(timedelta(hours=1))
    assert "Reminders are not running" in site.web.get("/").text


def test_mark_done_with_actual_minutes_feeds_the_buffer_samples(site: Site) -> None:
    ids = seed_today(site)
    resp = site.web.post(f"/tasks/{ids['t1']}/done", {"actual_min": "75"})
    assert resp.status_code == 303
    row = repo.get_task(site.db, ids["t1"])
    assert row is not None and row["status"] == "done" and row["actual_min"] == 75
    plain = site.web.post(f"/tasks/{ids['t2']}/done", {"actual_min": ""})
    assert plain.status_code == 303 and repo.get_task(site.db, ids["t2"])["status"] == "done"  # type: ignore[index]
    bad = site.web.post_follow(f"/tasks/{ids['t1']}/done", {"actual_min": "abc"})
    assert bad.status_code == 200
    assert site.web.post_follow("/tasks/9999/done", {}).status_code in (200, 404)


def test_snooze_menu_uses_the_daemon_helper_and_acknowledge_closes_it(site: Site) -> None:
    ids = seed_today(site)
    body = site.web.get("/").text
    for label in ("10 minutes", "1 hour", "This evening", "Tomorrow morning"):
        assert label in body
    resp = site.web.post(f"/instances/{ids['iid']}/snooze", {"option": "1h"})
    assert resp.status_code == 303
    inst = repo.get_instance(site.db, ids["iid"])
    assert inst is not None and inst["snooze_count"] == 1
    assert site.web.post_follow(f"/instances/{ids['iid']}/snooze", {"option": "bogus"}).status_code == 200
    assert repo.get_instance(site.db, ids["iid"])["snooze_count"] == 1  # type: ignore[index]
    site.web.post(f"/instances/{ids['iid']}/ack", {})
    assert repo.get_instance(site.db, ids["iid"])["status"] == "acknowledged"  # type: ignore[index]


def test_reschedule_is_a_proposal_never_a_move(site: Site) -> None:
    seed_availability(site)
    ids = seed_today(site)
    before = [tuple(r) for r in repo.list_time_blocks(site.db)]
    resp = site.web.post(f"/tasks/{ids['t1']}/reschedule", {"when": ""})
    assert resp.status_code == 303 and "/capture" in resp.headers["location"]
    assert [tuple(r) for r in repo.list_time_blocks(site.db)] == before
    props = site.proposals()
    assert props and all(p["status"] == "proposed" for p in props)
    page = site.web.follow(resp).text
    assert "Accept" in page and "Write the report" in page
    tomorrow = site.web.post(f"/tasks/{ids['t2']}/reschedule", {"when": "tomorrow"})
    assert tomorrow.status_code == 303 and any(p["kind"] == "defer" for p in site.proposals())
    assert repo.get_task(site.db, ids["t2"])["due_date"] is None  # type: ignore[index]


def test_sweep_runs_once_a_day_from_the_web_layer(site: Site) -> None:
    t = add_task(site.db, "Old block task")
    b = add_block(site.db, t, site.now - timedelta(days=1, hours=2), site.now - timedelta(days=1, hours=1))
    site.web.get("/")
    assert repo.get_time_block(site.db, b)["status"] == "slipped"  # type: ignore[index]


# ------------------------------------------------------------------ Plan


def test_plan_week_view_has_seven_days_and_proposes_additions_only(site: Site) -> None:
    seed_availability(site)
    add_task(site.db, "Write the report", estimate_min=60)
    add_task(site.db, "Fix the fence", estimate_min=45)
    body = site.web.get("/plan").text
    assert body.count('class="day') >= 7 and "Propose schedule" in body
    resp = site.web.post("/plan/propose", {})
    assert resp.status_code == 303
    committed_before = site.count("time_blocks")
    page = site.web.follow(resp).text
    assert "Added" in page or "Proposed additions" in page
    assert "Write the report" in page and "Accept" in page
    assert committed_before == 0 and site.count("proposals") >= 2


def test_plan_lists_unplaced_with_reasons(site: Site) -> None:
    add_task(site.db, "Huge study block", estimate_min=480, due_date="2026-11-27")
    with write_tx(site.db):
        repo.set_setting(site.db, "load_cap_min", 30, epoch(site.now))
    page = site.web.post_follow("/plan/propose", {}).text
    assert "Could not place" in page or "Not placed" in page


def test_morning_menu_lists_slipped_items_with_options_and_makes_proposals(site: Site) -> None:
    t = add_task(site.db, "Sort the garage")
    add_block(site.db, t, site.now - timedelta(days=1, hours=2), site.now - timedelta(days=1, hours=1))
    page = site.web.get("/plan/morning").text
    assert "Sort the garage" in page and "Shrink" in page and "Carry" in page and "Defer" in page
    resp = site.web.post(f"/tasks/{t}/option", {"option": "shrink"})
    assert resp.status_code == 303
    assert [p["kind"] for p in site.proposals()] == ["shrink"]
    assert repo.get_task(site.db, t)["mvv"] is None  # type: ignore[index]


@pytest.mark.parametrize("days", ["0", "15"])
def test_defer_refuses_a_day_out_of_range(site: Site, days: str) -> None:
    t = add_task(site.db, "Sort the garage")
    resp = site.web.post_follow(f"/tasks/{t}/option", {"option": "defer", "days": days})
    assert "within the next two weeks" in resp.text and site.proposals() == []


@pytest.mark.parametrize("target", ["/\t/evil.example", "/\t///evil.example", "/\r/evil.example", "/\n/evil.example"])
def test_redirect_targets_with_control_characters_are_refused(target: str) -> None:
    assert safe_next(target, "/") == "/"
    assert safe_next("/plan?day=1", "/") == "/plan?day=1"


def test_interruption_is_proposals(site: Site) -> None:
    t = add_task(site.db, "Write the report")
    b = add_block(site.db, t, site.now + timedelta(hours=1), site.now + timedelta(hours=2))
    resp = site.web.post("/plan/interrupt", {})
    assert resp.status_code == 303
    assert repo.get_time_block(site.db, b)["status"] == "committed"  # type: ignore[index]


# ------------------------------------------------------------------ Goals


def goal(
    site: Site, statement: str = "Run a half marathon in under two hours", target: str | None = "2027-04-15"
) -> int:
    with write_tx(site.db):
        return repo.insert_goal(site.db, epoch(site.now), statement=statement, target_date=target)


def decompose_reply() -> dict[str, Any]:
    action = {
        "title": "Run step one",
        "next_action": "Run the easy loop",
        "estimate_minutes": 30,
        "energy": "medium",
        "mvv": "Run for ten minutes",
        "if_then": "If it is 07:00 on a weekday, then I will put my shoes on.",
    }
    return {
        "needs_more": [],
        "projects": [
            {"title": "Build base", "outcome": "Run 5 km", "done_definition": "Ran 5 km", "next_actions": [action]}
        ],
    }


def test_goals_page_lists_goals_projects_and_decompose_makes_suggested_proposals(site: Site) -> None:
    gid = goal(site)
    with write_tx(site.db):
        pid = repo.insert_project(site.db, epoch(site.now), goal_id=gid, title="Training plan")
        repo.insert_task(site.db, epoch(site.now), project_id=pid, title="Buy shoes", next_action="Buy shoes")
    body = site.web.get("/goals").text
    assert "Run a half marathon" in body and "Training plan" in body and "Buy shoes" in body
    for field in ("wish", "outcome", "obstacle", "plan"):
        assert f'name="{field}"' in body
    site.reply(decompose_reply())
    resp = site.web.post(
        f"/goals/{gid}/decompose", {"wish": "run", "outcome": "5 km", "obstacle": "rain", "plan": "treadmill"}
    )
    assert resp.status_code == 303
    page = site.web.follow(resp).text
    assert "Suggested" in page and "Build base" in page
    assert site.count("projects") == 1, "nothing but the existing project: suggestions are proposals"
    button = re.search(r"<button[^>]*>\s*Accept all\s*</button>", page)
    assert button is None or "disabled" in button.group(0)


def test_decompose_needing_more_asks_and_creates_nothing(site: Site) -> None:
    gid = goal(site, "get healthier", None)
    site.reply({"needs_more": ["What exactly do you want to change, and by when?"], "projects": []})
    page = site.web.post_follow(f"/goals/{gid}/decompose", {}).text
    assert "What exactly do you want to change" in page and site.count("proposals") == 0


def test_decompose_unknown_goal_is_a_404(site: Site) -> None:
    assert site.web.post("/goals/999/decompose", {}).status_code == 404


# ------------------------------------------------------------------ Reminders


def test_reminders_page_shows_list_upcoming_quiet_hours_dnd_and_budget_from_owner_settings(site: Site) -> None:
    add_reminder(site.db, "Take the pills", site.now + timedelta(hours=3))
    context.set_nudge_budget(site.db, 3, now=site.now)
    context.set_quiet_hours(site.db, "22:00", "07:00", now=site.now)
    with write_tx(site.db):
        repo.insert_notification(
            site.db,
            epoch(site.now),
            kind="digest",
            soft=1,
            local_date="2026-11-27",
            title="Digest",
            body="Two items",
            channel="desktop",
            delivered_ok=1,
            dnd_active=0,
        )
    body = text_of(site.web.get("/reminders").text)
    assert "Take the pills" in body and "Upcoming" in body
    assert "1 of 3" in body, "the owner's budget, not the default 6"
    assert "22:00" in body and "07:00" in body
    assert re.search(r"Do Not Disturb:\s*off", body)
    site.app.state.ctx.dnd_probe = lambda: True
    assert re.search(r"Do Not Disturb:\s*on", text_of(site.web.get("/reminders").text))
    site.app.state.ctx.dnd_probe = lambda: None
    assert re.search(r"Do Not Disturb:\s*unknown", text_of(site.web.get("/reminders").text))


def test_reminders_quiet_hours_status_follows_the_clock(site: Site) -> None:
    assert "Quiet hours are not active" in text_of(site.web.get("/reminders").text)
    site.clock.set(site.now.replace(hour=22, minute=30))
    assert "Quiet hours are active" in text_of(site.web.get("/reminders").text)


# ------------------------------------------------------------------ Review


def test_review_shows_daily_facts_and_phrasing_without_scores(site: Site) -> None:
    t = add_task(site.db, "Write the report")
    tasks_ops.mark_done(site.db, t, now=site.now, actual_min=40)
    body = text_of(site.web.get("/review").text)
    assert "Today" in body and re.search(r"1 of 1", body)
    assert not re.search(r"streak|score|points|rank", body, re.I)


def test_weekly_review_runs_on_request_and_suggestions_are_proposals(site: Site) -> None:
    add_task(site.db, "Write the report")
    site.reply(
        {
            "summary": "A quiet week with room to spare.",
            "suggestions": [
                {
                    "kind": "capacity_change",
                    "payload": {"factor": 0.7, "scope": "next_week"},
                    "why": "A lower load may fit better.",
                }
            ],
        }
    )
    page = site.web.post_follow("/review/weekly", {}).text
    assert "A quiet week with room to spare." in page and "Lower the daily load" in page and "Accept" in page
    assert site.count("capacity_overrides") == 0
    again = site.web.post_follow("/review/weekly", {}).text
    assert "A quiet week with room to spare." in again and len(site.chat_requests()) == 1
    rid = repo.list_reviews(site.db, type="weekly")[0]["id"]
    resp = site.web.post(f"/review/{rid}/complete", {"reflection": "Fine week."})
    assert resp.status_code == 303
    assert repo.list_reviews(site.db, type="weekly")[0]["status"] == "done"


def test_weekly_review_without_llm_uses_template(site: Site) -> None:
    site.app.state.ctx.llm = None
    page = site.web.post_follow("/review/weekly", {}).text
    assert "Here is the week" in page or "planned" in page.lower()


# ------------------------------------------------------------------ copy rules over everything


def test_no_shame_words_or_rankings_on_any_page(site: Site) -> None:
    seed_today(site)
    t = add_task(site.db, "Sort the garage")
    add_block(site.db, t, site.now - timedelta(days=1, hours=2), site.now - timedelta(days=1, hours=1))
    site.reply({"status": 500}, sticky=True)
    site.web.post("/capture", {"text": "ring the vet", "source": "text"})
    pages = [*PAGES, "/capture/manual"]
    for path in pages:
        body = text_of(site.web.get(path).text).lower()
        for word in (*BANNED, "!!", "streak"):
            assert word not in body, (path, word)


def test_web_copy_module_is_clean_by_construction() -> None:
    from momentum.llm import copy_rules
    from momentum.web import copy as web_copy

    for name, text in web_copy.all_copy().items():
        assert copy_rules.lint(text) == [], name
        assert not re.search(r"streak|score|points", text, re.I), name
    assert TZ  # keep the import used
    with pytest.raises(ValueError, match="copy"):
        web_copy.assert_clean("You are behind on this")


def test_proposal_count_helper_is_consistent(site: Site) -> None:
    assert proposals.list_proposals(site.db) == []
