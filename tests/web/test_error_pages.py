"""Browser navigations get an HTML error page in the app's layout; API, JSON and htmx requests keep plain text."""

from __future__ import annotations

import sqlite3

import pytest
from webhelpers import ORIGIN, Site

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


def test_a_browser_gets_an_html_404_with_the_navigation_and_a_way_back(site: Site) -> None:
    resp = site.web.get("/no/such/page", headers=BROWSER)
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert "<nav" in resp.text and 'href="/"' in resp.text
    assert "That page does not exist" in resp.text
    assert "Traceback" not in resp.text


def test_the_path_is_never_echoed_into_the_page(site: Site) -> None:
    resp = site.web.get("/<script>alert(1)</script>", headers=BROWSER)
    assert resp.status_code == 404 and "<script>alert" not in resp.text


def test_a_browser_post_refused_by_the_security_guard_gets_html_with_the_reason(site: Site) -> None:
    resp = site.web.post("/settings/notifications/read", {}, csrf=False, headers=BROWSER)
    assert resp.status_code == 403
    assert resp.headers["content-type"].startswith("text/html")


def test_method_not_allowed_is_html_for_a_browser(site: Site) -> None:
    resp = site.web.get("/settings/notifications/test", headers=BROWSER)
    assert resp.status_code == 405
    assert resp.headers["content-type"].startswith("text/html") and "Method Not Allowed" not in resp.text


def test_plain_text_stays_for_clients_that_do_not_ask_for_html(site: Site) -> None:
    for headers in ({}, {"Accept": "*/*"}, {"Accept": "application/json"}):
        resp = site.web.get("/no/such/page", headers=headers)
        assert resp.status_code == 404
        assert resp.headers["content-type"].startswith("text/plain")
        assert "<" not in resp.text


def test_htmx_requests_stay_plain_text_even_when_they_accept_html(site: Site) -> None:
    resp = site.web.get("/no/such/page", headers={**BROWSER, "HX-Request": "true"})
    assert resp.status_code == 404 and resp.headers["content-type"].startswith("text/plain")


def test_json_preferred_over_html_stays_plain(site: Site) -> None:
    resp = site.web.get("/no/such/page", headers={"Accept": "application/json, text/html;q=0.1"})
    assert resp.headers["content-type"].startswith("text/plain")


def test_the_voice_route_keeps_its_json_errors_for_a_browser_accept(site: Site) -> None:
    resp = site.web.request(
        "POST",
        "/voice",
        content=b"",
        headers={**BROWSER, "Content-Type": "audio/webm", "X-CSRF-Token": site.web.token, "Origin": ORIGIN},
    )
    assert resp.headers["content-type"].startswith("application/json")


# ------------------------------------------------------------------ D7: a write that cannot be saved


def _break_writes(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr("momentum.db.repo.insert_task", boom)


@pytest.mark.parametrize(
    "message", ["database or disk is full", "disk I/O error", "attempt to write a readonly database"]
)
def test_a_write_that_cannot_be_saved_is_a_friendly_503_page_not_a_500(
    site: Site, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    _break_writes(monkeypatch, message)
    resp = site.web.post("/capture/manual", {"title": "Buy flour", "estimate_min": "20"}, headers=BROWSER)
    assert resp.status_code == 503
    assert resp.headers["content-type"].startswith("text/html")
    text = resp.text
    assert "could not be saved" in text and "disk may be full" in text and "Free some space" in text
    assert "Nothing you saved before has been lost" in text and "<nav" in text
    assert "Traceback" not in text and "OperationalError" not in text and message not in text
    assert "Internal Server Error" not in text


def test_the_503_is_plain_text_for_api_clients_and_other_database_errors_stay_errors(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_writes(monkeypatch, "database or disk is full")
    resp = site.web.post("/capture/manual", {"title": "Buy flour", "estimate_min": "20"})
    assert resp.status_code == 503 and resp.headers["content-type"].startswith("text/plain")
    assert "could not be saved" in resp.text
    _break_writes(monkeypatch, "no such table: tasks")
    with pytest.raises(sqlite3.OperationalError):  # a real bug is not disguised as a full disk
        site.web.post("/capture/manual", {"title": "Buy flour", "estimate_min": "20"})


def test_the_503_page_shows_up_with_the_database_still_usable(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    _break_writes(monkeypatch, "database or disk is full")
    assert site.web.post("/capture/manual", {"title": "A", "estimate_min": "20"}).status_code == 503
    monkeypatch.undo()
    assert site.web.get("/").status_code == 200, "reads keep working, and writes work again once there is space"
