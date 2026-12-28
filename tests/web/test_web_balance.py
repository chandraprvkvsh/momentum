"""The Balance page and JSON: rendering, CSRF and Origin, 404/405, quick log, targets, consent, confirm, privacy."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from webhelpers import T0, Site

from momentum.balance import store
from momentum.balance.adapters.vitalis import VitalisFacts
from momentum.balance.adapters.work import WorkFacts
from momentum.balance.service import Readers
from momentum.services import export
from momentum.web import copy as web_copy

BROWSER = {"Accept": "text/html"}


def fake_readers(calls: list[str]) -> Readers:
    def work(url: str, token: str, week_start: date, today: date) -> WorkFacts:
        calls.append("work")
        return WorkFacts(True, outreach_sent=4, deadline_days=(3,), as_of="2026-11-27T09:00:00Z")

    def vitalis(path: str, week: Any, minutes: int) -> VitalisFacts:
        calls.append("vitalis")
        return VitalisFacts(exercise_days=("2026-11-24",), sleep_met_days=(), sleep_logged_days=())

    return Readers(work=work, vitalis=vitalis)


def test_page_renders_the_facts_table_forms_and_a_nav_link(site: Site) -> None:
    resp = site.web.get("/balance", headers=BROWSER)
    assert resp.status_code == 200
    html = resp.text
    assert '<a href="/balance" aria-current="page">Balance</a>' in html
    assert '<table class="counts">' in html and 'scope="row"' in html
    assert "Relationship time" in html and "0 of 2" in html
    for form in ("/balance/log", "/balance/targets", "/balance/sources", "/balance/suggest"):
        assert f'action="{form}"' in html
    assert html.count('name="csrf_token"') >= 4
    assert "Outreach sent" in html and "turned off" in html


def test_page_works_without_javascript_and_has_labelled_controls(site: Site) -> None:
    html = site.web.get("/balance").text
    assert "onclick" not in html and "<script" not in html.replace('<script src="/static/app.js" defer></script>', "")
    for control_id in re.findall(r'<(?:input|select)[^>]*\sid="([^"]+)"', html):
        assert f'for="{control_id}"' in html, f"{control_id} has no label"
    assert "<h1>Balance</h1>" in html and html.count("<h1>") == 1


def test_page_copy_passes_the_project_lint(site: Site) -> None:
    html = site.web.get("/balance").text
    text = re.sub(r"<[^>]+>", " ", html)
    lead = text.split("Plain counts", 1)[1].split("Where the numbers", 1)[0]
    web_copy.assert_clean("Plain counts" + lead)


def test_json_endpoint_is_read_only_counts_without_private_fields(site: Site) -> None:
    store.add_log(site.db, kind="relationship", local_date="2026-11-25", minutes=60, label="Quiet dinner",
                  today=date(2026, 11, 27), now_s=1)  # fmt: skip
    resp = site.web.get("/api/balance")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("application/json")
    assert resp.headers["cache-control"] == "no-store"
    data = resp.json()
    assert data["schema_version"] == 1 and data["week"]["start"] == "2026-11-23"
    assert {r["metric"] for r in data["rows"]} >= {"exercise", "quality_time", "deep_work"}
    assert "Quiet dinner" not in resp.text
    assert site.web.post("/api/balance", {}).status_code == 405


def test_host_and_origin_rules_apply_to_the_new_routes(site: Site) -> None:
    assert site.web.get("/balance", headers={"Host": "evil.example:8765"}).status_code == 400
    assert site.web.get("/api/balance", headers={"Host": "evil.example:8765"}).status_code == 400
    for path in ("/balance/log", "/balance/targets", "/balance/sources", "/balance/suggest", "/balance/log/1/delete"):
        assert site.web.post(path, {}, origin="http://evil.example").status_code == 403
        assert site.web.post(path, {}, origin=None).status_code == 403
        assert site.web.post(path, {}, csrf=False).status_code == 403
        assert site.web.post(path, {}, csrf="wrong-token").status_code == 403
    assert site.count("balance_log") == 0 and site.count("proposals") == 0


def test_unknown_balance_paths_and_methods_are_404_405(site: Site) -> None:
    assert site.web.get("/balance/nope", headers=BROWSER).status_code == 404
    assert site.web.get("/balance/log", headers=BROWSER).status_code == 405
    assert site.web.post("/balance", {}).status_code == 405
    assert site.web.post("/balance/log/abc/delete", {}).status_code in (404, 422)
    resp = site.web.get("/balance/<script>", headers=BROWSER)
    assert resp.status_code == 404 and "<script>" not in resp.text


def test_quick_log_saves_and_the_page_shows_the_count(site: Site) -> None:
    resp = site.web.post_follow(
        "/balance/log", {"kind": "relationship", "date": "2026-11-25", "minutes": "90", "label": "Date night"}
    )
    assert "Saved." in resp.text and "1 of 2" in resp.text and "Date night" in resp.text
    resp = site.web.post_follow("/balance/log", {"kind": "sleep", "date": "2026-11-25", "hours": "7,5"})
    assert "1 of 5" in resp.text
    (row,) = site.db.execute("SELECT * FROM balance_log WHERE kind='sleep'").fetchall()
    assert row["minutes"] == 450


def test_quick_log_errors_are_shown_and_store_nothing(site: Site) -> None:
    for data in (
        {"kind": "exercise", "date": "2026-12-25", "minutes": "30"},
        {"kind": "exercise", "date": "2026-11-25", "minutes": "abc"},
        {"kind": "exercise", "date": "2026-11-25", "minutes": "0"},
        {"kind": "sleep", "date": "2026-11-25", "hours": "lots"},
        {"kind": "bogus", "date": "2026-11-25", "minutes": "5"},
    ):
        text = site.web.post_follow("/balance/log", data).text
        assert 'class="flash error"' in text
    assert site.count("balance_log") == 0


def test_label_markup_is_escaped_and_crisis_wording_is_held_not_stored(site: Site) -> None:
    site.web.post_follow(
        "/balance/log",
        {"kind": "relationship", "date": "2026-11-25", "minutes": "30", "label": "<img src=x onerror=alert(1)>"},
    )
    page = site.web.get("/balance").text
    assert "<img" not in page, "angle brackets are removed from labels, and anything left is escaped"
    held = site.web.post(
        "/balance/log",
        {"kind": "relationship", "date": "2026-11-25", "minutes": "30", "label": "I want to kill myself"},
    )
    assert held.status_code == 200 and "I want to kill myself" not in held.text
    assert site.count("balance_log") == 1, "the held label was not stored"


def test_delete_removes_an_entry_and_a_missing_one_is_harmless(site: Site) -> None:
    site.web.post_follow("/balance/log", {"kind": "exercise", "date": "2026-11-25", "minutes": "30"})
    eid = site.db.execute("SELECT id FROM balance_log").fetchone()[0]
    assert "Removed." in site.web.post_follow(f"/balance/log/{eid}/delete", {}).text
    assert "already gone" in site.web.post_follow(f"/balance/log/{eid}/delete", {}).text


def test_targets_form_saves_and_rejects_all_or_nothing(site: Site) -> None:
    form = {
        f"target_{k}": v
        for k, v in dict(deep_work="5", outreach="12", exercise="4", sleep="6", quality_time="3", rest="1").items()
    }
    form.update(
        {
            "ws_exercise": "06:00",
            "we_exercise": "08:00",
            "bm_exercise": "45",
            "wd_exercise_0": "on",
            "wd_exercise_2": "on",
            "kw_exercise": "Gym, run",
            "sleep_hours": "6.5",
        }
    )
    assert "Targets saved." in site.web.post_follow("/balance/targets", form).text
    got = store.load_targets(site.db)
    assert (
        got["exercise"].target == 4
        and got["exercise"].weekdays == (0, 2)
        and got["exercise"].keywords == ("gym", "run")
    )
    assert got["quality_time"].target == 3 and store.sleep_min_minutes(site.db) == 390
    bad = {**form, "target_rest": "500"}
    assert 'class="flash error"' in site.web.post_follow("/balance/targets", bad).text
    assert store.load_targets(site.db)["exercise"].target == 4
    assert 'class="flash error"' in site.web.post_follow("/balance/targets", {**form, "target_rest": ""}).text
    assert 'class="flash error"' in site.web.post_follow("/balance/targets", {**form, "sleep_hours": "x"}).text


def test_consent_is_off_by_default_and_gates_the_sources(site: Site) -> None:
    calls: list[str] = []
    site.app.state.ctx.balance_readers = fake_readers(calls)
    html = site.web.get("/balance").text
    assert (
        'name="consent_work" value="on" checked' not in html and 'name="consent_vitalis" value="on" checked' not in html
    )
    site.web.get("/api/balance")
    assert calls == [], "no source is touched until it is switched on"
    form = {
        "consent_work": "on",
        "work_url": "http://127.0.0.1:8767",
        "work_token_file": "/tmp/x/token",
        "vitalis_path": "",
    }
    assert "Sources saved." in site.web.post_follow("/balance/sources", form).text
    assert store.consent(site.db) == {"work": True, "vitalis": False}
    calls.clear()
    data = site.web.get("/api/balance").json()
    assert calls == ["work"]
    assert next(r for r in data["rows"] if r["metric"] == "outreach")["done"] == 4
    form.pop("consent_work")
    site.web.post_follow("/balance/sources", form)
    assert store.consent(site.db) == {"work": False, "vitalis": False}


def test_source_locations_are_validated(site: Site) -> None:
    for bad in ({"work_url": "http://example.com"}, {"work_token_file": "relative"}, {"vitalis_path": "x/y.db"}):
        assert 'class="flash error"' in site.web.post_follow("/balance/sources", bad).text
    assert store.load_source_config(site.db) == store.SourceConfig()


def test_an_unavailable_source_shows_its_reason_on_the_page_not_an_error(site: Site) -> None:
    site.web.post_follow("/balance/sources", {"consent_vitalis": "on", "vitalis_path": "/nonexistent/v.db"})
    resp = site.web.get("/balance")
    assert resp.status_code == 200 and "database file not found" in resp.text


def test_confirm_makes_a_proposal_then_accept_makes_the_block(site: Site) -> None:
    page = site.web.get("/balance").text
    key = re.search(r'name="key" value="(quality_time:[^"]+)"', page)
    assert key, "a relationship suggestion is offered on an empty week"
    resp = site.web.post("/balance/suggest", {"key": key.group(1)})
    assert resp.status_code == 303 and resp.headers["location"].startswith("/plan?batch=")
    assert site.count("time_blocks") == 0
    (prop,) = site.proposals(status="proposed")
    assert prop["origin"] == "schedule" and prop["kind"] == "time_block"
    plan = site.web.follow(resp).text
    assert "Time together" in plan
    assert site.web.post(f"/proposals/{prop['id']}/accept", {}).status_code in (302, 303)
    assert site.count("time_blocks") == 1


def test_confirm_with_a_bad_key_is_refused_politely(site: Site) -> None:
    text = site.web.post_follow("/balance/suggest", {"key": "quality_time:1:2"}).text
    assert "no longer available" in text and site.count("proposals") == 0


def test_balance_data_is_in_exports_and_erased_by_forget(site: Site) -> None:
    site.web.post_follow(
        "/balance/log", {"kind": "relationship", "date": "2026-11-25", "minutes": "30", "label": "Walk"}
    )
    site.web.post_follow("/balance/sources", {"consent_work": "on"})
    exported = export.export_data(site.db, now=T0)
    assert exported["tables"]["balance_log"] and exported["tables"]["balance_consent"]
    site.web.post_follow("/settings/forget", {"confirm": web_copy.COPY["forget_phrase"]})
    assert site.count("balance_log") == 0 and site.count("balance_consent") == 0 and site.count("balance_target") == 0
    assert store.consent(site.db) == {"work": False, "vitalis": False}


def test_no_balance_text_goes_to_the_model(site: Site) -> None:
    site.web.post_follow(
        "/balance/log", {"kind": "relationship", "date": "2026-11-25", "minutes": "30", "label": "Walk"}
    )
    site.web.get("/balance")
    site.web.get("/api/balance")
    assert site.all_chat_requests() == []


def test_the_week_boundary_follows_the_local_zone(site: Site) -> None:
    from datetime import UTC, datetime

    site.clock.set(datetime(2026, 11, 29, 23, 30, tzinfo=UTC))  # Sunday night in London
    assert site.web.get("/api/balance").json()["week"]["start"] == "2026-11-23"
    site.clock.set(datetime(2026, 11, 30, 0, 30, tzinfo=UTC))
    assert site.web.get("/api/balance").json()["week"]["start"] == "2026-11-30"
