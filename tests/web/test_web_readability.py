"""First-run readability: repeats are shown in words, and an empty week says why nothing can be placed."""

from __future__ import annotations

from webhelpers import Site, add_task, epoch, seed_availability, text_of

from momentum.db import repo
from momentum.db.connection import write_tx

HINT = "default hours"


def test_reminder_repeats_are_shown_in_words(site: Site) -> None:
    now_s = epoch(site.now)
    with write_tx(site.db):
        rec = repo.insert_recurrence(
            site.db, now_s, rrule="FREQ=DAILY", dtstart_local="2026-11-01T07:00", time_mode="floating"
        )
        repo.insert_reminder(
            site.db, now_s, title="Water the starter", recurrence_id=rec, tz=site.tz, **{"class": "explicit"}
        )
    body = text_of(site.web.get("/reminders").text)
    assert "Every day at 07:00" in body and "FREQ=" not in body


def test_plan_without_availability_says_it_used_default_hours_and_where_to_change_them(site: Site) -> None:
    add_task(site.db, "Order flour")
    page = site.web.post("/plan/propose", {}).headers["location"]
    html = site.web.get(page).text
    assert HINT in text_of(html).lower() and 'href="/context"' in html
    assert "Order flour" in text_of(html), "a fresh install plans into the default hours instead of nothing"
    seed_availability(site)
    page = site.web.post("/plan/propose", {}).headers["location"]
    assert HINT not in text_of(site.web.get(page).text).lower()
