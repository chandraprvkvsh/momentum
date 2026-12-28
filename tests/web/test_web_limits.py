"""D8 for the planner: long list pages show a capped list with the real count and a way to see all of
it, and oversize input is refused with a clear message that names the limit (never a bare 400 or a stack trace)."""

from __future__ import annotations

from webhelpers import Site, add_task, epoch, text_of

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.web import queries
from momentum.web.core import MAX_FIELD_CHARS

BROWSER = {"Accept": "text/html"}


def test_the_goal_tree_shows_the_first_tasks_of_a_project_with_the_real_count(site: Site) -> None:
    now_s = epoch(site.now)
    with write_tx(site.db):
        gid = repo.insert_goal(site.db, now_s, statement="Write the book")
        pid = repo.insert_project(site.db, now_s, goal_id=gid, title="Draft")
    for n in range(queries.TASKS_PER_PROJECT + 30):
        add_task(site.db, f"Chapter step {n}", project_id=pid)
    html = site.web.get("/goals").text
    assert html.count("<li>Chapter step") == queries.TASKS_PER_PROJECT
    text = text_of(html)
    assert f"Showing the first {queries.TASKS_PER_PROJECT} of {queries.TASKS_PER_PROJECT + 30} tasks" in text
    assert 'href="/goals?all=1"' in html
    full = site.web.get("/goals?all=1").text
    assert full.count("<li>Chapter step") == queries.TASKS_PER_PROJECT + 30
    assert "Showing the first" not in text_of(full)


def test_a_short_goal_page_has_no_cap_note(site: Site) -> None:
    now_s = epoch(site.now)
    with write_tx(site.db):
        gid = repo.insert_goal(site.db, now_s, statement="Small goal")
        pid = repo.insert_project(site.db, now_s, goal_id=gid, title="P")
    add_task(site.db, "Only step", project_id=pid)
    assert "Showing the first" not in text_of(site.web.get("/goals").text)


def test_the_reminder_list_is_capped_with_a_count_and_a_show_all_link(site: Site) -> None:
    now_s = epoch(site.now)
    with write_tx(site.db):
        for n in range(queries.REMINDERS_SHOWN + 25):
            repo.insert_reminder(
                site.db, now_s, title=f"Water plant {n}", fire_local="2026-12-05T09:00", tz=site.tz, **{"class": "soft"}
            )
    html = site.web.get("/reminders").text
    assert html.count("Water plant") == queries.REMINDERS_SHOWN
    assert f"Showing the first {queries.REMINDERS_SHOWN} of {queries.REMINDERS_SHOWN + 25} reminders" in text_of(html)
    assert site.web.get("/reminders?all=1").text.count("Water plant") == queries.REMINDERS_SHOWN + 25


def test_an_oversize_form_body_is_refused_with_the_limit_in_the_message(site: Site) -> None:
    big = {"title": "x" * (300 * 1024), "estimate_min": "20"}
    resp = site.web.post("/capture/manual", big)
    assert resp.status_code == 413
    assert "256 KiB" in resp.text and "too large" in resp.text
    assert "Traceback" not in resp.text


def test_an_oversize_text_field_is_a_422_that_names_the_limit(site: Site) -> None:
    resp = site.web.post(
        "/capture/manual", {"title": "x" * (MAX_FIELD_CHARS + 1), "estimate_min": "20"}, headers=BROWSER
    )
    assert resp.status_code == 422
    text = text_of(resp.text)
    assert f"“title” field is too long ({MAX_FIELD_CHARS + 1:,} characters; the limit is {MAX_FIELD_CHARS:,})" in text
    assert "Shorten it and try again" in text and "<nav" in resp.text
    plain = site.web.post("/capture/manual", {"title": "x" * (MAX_FIELD_CHARS + 1)})
    assert plain.status_code == 422 and plain.headers["content-type"].startswith("text/plain")
    assert "the limit is 10,000" in plain.text


def test_a_field_at_the_limit_and_normal_posts_still_work(site: Site) -> None:
    ok = site.web.post("/capture/manual", {"title": "Buy flour", "estimate_min": "20"})
    assert ok.status_code == 303
    edge = site.web.post("/capture/manual", {"title": "y" * MAX_FIELD_CHARS, "estimate_min": "20"})
    assert edge.status_code == 303, "exactly at the limit is accepted (the title itself is shortened by the task code)"


def test_the_calendar_and_import_uploads_keep_their_own_larger_caps(site: Site) -> None:
    from momentum.web.app import BODY_RULES

    assert BODY_RULES["/calendar/import"] > 1024 * 1024
    assert BODY_RULES["/settings/import"] > BODY_RULES["/calendar/import"]
    assert BODY_RULES["/voice"] > 5 * 1024 * 1024 - 1
