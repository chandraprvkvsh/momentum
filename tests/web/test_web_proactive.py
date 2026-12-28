"""P12 web: the Settings controls (off / in the app only / desktop notification) and the Today proposal list.

Opening a page writes nothing and never calls the model. Accepting or rejecting uses the ordinary proposal routes.
"""

from __future__ import annotations

import re
from datetime import timedelta

from webhelpers import BANNED, ORIGIN, Site, add_block, add_task, epoch, text_of

from momentum.db import repo
from momentum.services import proactive

SCRIPT = "<script>alert(1)</script>"


def overload(site: Site, title: str = "Big job") -> list[int]:
    ids = []
    for n in range(3):
        tid = add_task(site.db, f"{title} {n}", priority=n + 1, estimate_min=100)
        day = site.now.replace(hour=9) + timedelta(days=n)
        add_block(site.db, tid, day, day + timedelta(minutes=400), title=f"{title} {n}")
        ids.append(tid)
    return ids


def bundle(site: Site) -> proactive.BundleResult:
    res = proactive.create_bundle(site.db, now=site.now, tz=site.tz)
    assert res.status == "created", res
    return res


def tables(site: Site) -> dict[str, list[tuple[object, ...]]]:
    names = [
        r[0]
        for r in site.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        if r[0] not in ("llm_calls", "settings", "reviews")
    ]
    return {n: [tuple(r) for r in site.db.execute(f"SELECT * FROM {n} ORDER BY rowid")] for n in names}  # noqa: S608


# ------------------------------------------------------------------ Settings


def test_settings_shows_the_three_choices_with_in_app_selected_by_default(site: Site) -> None:
    html = site.web.get("/settings").text
    assert "Suggested adjustments" in text_of(html)
    select = re.search(r'<select[^>]*name="mode".*?</select>', html, re.S)
    assert select is not None
    options = re.findall(r'<option value="(\w+)"( selected)?', select.group(0))
    assert [o[0] for o in options] == ["off", "in_app", "notify"]
    assert [o[0] for o in options if o[1]] == ["in_app"]
    checkbox = re.search(r'<input[^>]*name="daily_plan"[^>]*>', html)
    assert checkbox is not None and "checked" not in checkbox.group(0)


def test_saving_the_choices_stores_them_and_the_page_shows_them(site: Site) -> None:
    page = site.web.post_follow("/settings/proactive", {"mode": "notify", "daily_plan": "on"})
    assert "Saved." in text_of(page.text)
    assert proactive.get_mode(site.db) == "notify" and proactive.get_daily_plan_notify(site.db) is True
    html = site.web.get("/settings").text
    assert re.search(r'<option value="notify" selected', html)
    assert re.search(r'<input[^>]*name="daily_plan"[^>]*checked', html)
    site.web.post_follow("/settings/proactive", {"mode": "off"})
    assert proactive.get_mode(site.db) == "off" and proactive.get_daily_plan_notify(site.db) is False


def test_an_unknown_choice_is_refused_and_nothing_changes(site: Site) -> None:
    page = site.web.post_follow("/settings/proactive", {"mode": "autopilot"})
    assert "Saved." not in text_of(page.text)
    assert proactive.get_mode(site.db) == "in_app"
    page = site.web.post_follow("/settings/proactive", {})
    assert "Saved." not in text_of(page.text) and proactive.get_mode(site.db) == "in_app"


def test_the_settings_post_needs_the_csrf_token_and_a_same_site_origin(site: Site) -> None:
    assert site.web.post("/settings/proactive", {"mode": "notify"}, csrf=False).status_code == 403
    assert site.web.post("/settings/proactive", {"mode": "notify"}, csrf="wrong").status_code == 403
    assert site.web.post("/settings/proactive", {"mode": "notify"}, origin="http://evil.example").status_code == 403
    assert site.web.post("/settings/proactive", {"mode": "notify"}, origin=None).status_code == 403
    assert proactive.get_mode(site.db) == "in_app"


# ------------------------------------------------------------------ Today


def test_today_lists_the_open_bundle_with_accept_and_reject(site: Site) -> None:
    ids = overload(site)
    res = bundle(site)
    html = site.web.get("/").text
    assert 'id="adjustments"' in html and "Suggested adjustments" in text_of(html)
    pid = res.proposal_ids[0]
    assert f'action="/proposals/{pid}/accept"' in html and f'action="/proposals/{pid}/reject"' in html
    assert re.search(r'name="next" value="/"', html)
    page = text_of(html)
    assert "Nothing changes unless you accept" in page
    assert f"Big job {2}" in page and ids  # the item that would move is named
    assert site.chat_requests() == [] and site.all_chat_requests() == []


def test_today_without_a_bundle_has_no_adjustments_section(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    assert 'id="adjustments"' not in site.web.get("/").text


def test_an_expired_bundle_is_not_shown_even_before_the_daemon_expires_it(site: Site) -> None:
    overload(site)
    bundle(site)
    site.clock.advance(timedelta(hours=23))
    assert 'id="adjustments"' in site.web.get("/").text
    site.clock.advance(timedelta(hours=1))
    assert 'id="adjustments"' not in site.web.get("/").text


def test_turning_the_adjustments_off_hides_the_section(site: Site) -> None:
    overload(site)
    bundle(site)
    proactive.set_mode(site.db, "off", now=site.now)
    assert 'id="adjustments"' not in site.web.get("/").text


def test_opening_today_writes_nothing(site: Site) -> None:
    overload(site)
    bundle(site)
    site.web.get("/")  # the first load of the day sweeps once; after that a load is read-only
    before = tables(site)
    for _ in range(3):
        site.web.get("/")
    assert tables(site) == before
    assert site.all_chat_requests() == []


def test_accepting_from_today_applies_that_one_change_and_returns_to_today(site: Site) -> None:
    ids = overload(site)
    res = bundle(site)
    blocks = [tuple(r) for r in site.db.execute("SELECT * FROM time_blocks ORDER BY id")]
    resp = site.web.post(f"/proposals/{res.proposal_ids[0]}/accept", {"next": "/"})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/")
    task = repo.get_task(site.db, ids[2])
    assert task is not None and task["due_date"] == "2026-11-30"
    assert [tuple(r) for r in site.db.execute("SELECT * FROM time_blocks ORDER BY id")] == blocks
    assert 'id="adjustments"' not in site.web.get("/").text, "nothing left open"


def test_rejecting_from_today_changes_nothing(site: Site) -> None:
    ids = overload(site)
    res = bundle(site)
    base = [tuple(r) for r in site.db.execute("SELECT * FROM tasks ORDER BY id")]
    site.web.post(f"/proposals/{res.proposal_ids[0]}/reject", {"next": "/"})
    assert [tuple(r) for r in site.db.execute("SELECT * FROM tasks ORDER BY id")] == base
    assert repo.get_proposal(site.db, res.proposal_ids[0])["status"] == "rejected"  # type: ignore[index]
    assert ids


def test_titles_in_the_list_are_escaped(site: Site) -> None:
    overload(site, title=f"Big {SCRIPT}")
    bundle(site)
    html = site.web.get("/").text
    assert SCRIPT not in html and "&lt;script&gt;" in html


def test_the_list_uses_neutral_words(site: Site) -> None:
    overload(site)
    bundle(site)
    page = text_of(site.web.get("/").text).lower()
    section = page[page.index("suggested adjustments") :]
    for word in BANNED:
        assert word not in section, word
    assert ORIGIN and epoch(site.now)
