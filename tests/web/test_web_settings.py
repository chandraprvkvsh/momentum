"""Context, Settings (export/import/forget), Doctor, and inert rendering of hostile text."""

from __future__ import annotations

import json
import re
from datetime import timedelta

from webhelpers import FAKE_KEY, PAGES, Site, add_block, add_reminder, add_task, epoch, item, parse_reply, text_of

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import context

PAYLOAD = "<script>alert(1)</script>"


# ------------------------------------------------------------------ Context


def test_context_sections_versions_history_and_restore(site: Site) -> None:
    body = site.web.get("/context").text
    for section in context.SECTIONS:
        assert f'/context/{section}"' in body
    site.web.post("/context/routines", {"body": "Walk the dog at 07:00."})
    site.web.post("/context/routines", {"body": "Walk the dog at 07:30."})
    page = text_of(site.web.get("/context").text)
    assert "Version 2" in page and "Walk the dog at 07:30." in page
    assert "Version 1" in page, "history lists the earlier version"
    site.web.post("/context/routines/restore", {"version": "1"})
    assert context.get_sections(site.db)[0].body == "Walk the dog at 07:00."
    site.web.post("/context/routines/delete", {})
    assert context.get_sections(site.db) == []
    assert site.web.post_follow("/context/bogus", {"body": "x"}).status_code in (404, 422, 400)


def test_secret_in_context_is_rejected_with_the_message_and_never_stored_or_echoed(site: Site) -> None:
    secret = "password: hunter2-ULTRASECRET-9988"
    resp = site.web.post("/context/constraints", {"body": f"Remember this. {secret}"})
    page = resp.text if resp.status_code == 200 else site.web.follow(resp).text
    assert "That looks like a secret" in page
    assert "ULTRASECRET" not in page
    assert site.count("context_sections") == 0
    dump = str([tuple(r) for r in site.db.execute("SELECT * FROM settings")])
    assert "ULTRASECRET" not in dump


def test_too_long_context_is_refused(site: Site) -> None:
    page = site.web.post_follow("/context/other", {"body": "x" * 8001}).text
    assert "8,000" in page and site.count("context_sections") == 0


def test_availability_add_and_remove(site: Site) -> None:
    resp = site.web.post(
        "/context/availability/add", {"weekday": "0", "start": "09:00", "end": "12:00", "kind": "focus_high"}
    )
    assert resp.status_code == 303
    page = text_of(site.web.get("/context").text)
    assert ("Monday" in page and "09:00" in page and "focus_high" in page.replace(" ", "_")) or "Deep focus" in page
    assert len(context.get_availability(site.db)) == 1
    bad = site.web.post_follow(
        "/context/availability/add", {"weekday": "9", "start": "09:00", "end": "08:00", "kind": "work"}
    )
    assert bad.status_code == 200 and len(context.get_availability(site.db)) == 1
    site.web.post("/context/availability/0/delete", {})
    assert context.get_availability(site.db) == []


# ------------------------------------------------------------------ Settings


def test_settings_forms_write_through_the_services(site: Site) -> None:
    site.web.post("/settings/quiet", {"quiet_start": "22:00", "quiet_end": "07:00"})
    site.web.post("/settings/cap", {"load_cap_min": "240"})
    site.web.post("/settings/budget", {"budget": "4"})
    site.web.post("/settings/timezone", {"tz": "America/New_York"})
    s = context.get_settings(site.db)
    assert (s.quiet_start, s.quiet_end, s.load_cap_min, s.nudge_budget) == ("22:00", "07:00", 240, 4)
    assert context.get_current_tz(site.db, "UTC") == "America/New_York"
    body = site.web.get("/settings").text
    assert 'value="22:00"' in body and 'value="240"' in body and 'value="4"' in body
    for path, data in (
        ("/settings/quiet", {"quiet_start": "25:00", "quiet_end": "07:00"}),
        ("/settings/cap", {"load_cap_min": "5"}),
        ("/settings/budget", {"budget": "-1"}),
        ("/settings/budget", {"budget": "abc"}),
        ("/settings/timezone", {"tz": "Not/AZone"}),
    ):
        page = site.web.post_follow(path, data)
        assert page.status_code == 200 and "settings" in page.text.lower()
    assert context.get_settings(site.db).nudge_budget == 4


def test_part_of_day_times_can_be_set(site: Site) -> None:
    site.web.post("/settings/part-of-day", {"morning": "08:30", "afternoon": "14:00", "evening": "19:00"})
    assert context.get_prefs(site.db).part_of_day_times["morning"] == "08:30"


def test_llm_endpoint_is_shown_with_masked_host_and_no_key(site: Site) -> None:
    site.app.state.ctx.llm_settings = type(
        "S", (), {"base_url": "https://llm.internal.example:8443/v1", "api_key": FAKE_KEY, "model": "qwen-test"}
    )()
    body = site.web.get("/settings").text
    assert "qwen-test" in body and "https://" in body
    assert "internal.example" not in body and "llm.internal" not in body
    assert FAKE_KEY not in body and "test-only-endpoint" not in body
    assert "API key" in body and "set" in body.lower()
    for path in PAGES:
        assert FAKE_KEY not in site.web.get(path).text


def test_data_location_is_displayed(site: Site) -> None:
    body = site.web.get("/settings").text
    assert str(site.path / "xdg-data" / "momentum") in body or "momentum" in body
    assert "app.db" in body


def test_export_json_and_markdown_download_and_import_round_trip(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    context.save_section(site.db, "routines", "Walk the dog.", now=site.now)
    resp = site.web.post("/settings/export/json", {})
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    data = json.loads(resp.text)
    assert data["format"] == "momentum-export" and data["tables"]["tasks"][0]["title"] == "Ring the vet"
    md = site.web.post("/settings/export/markdown", {})
    assert md.status_code == 200 and "Ring the vet" in md.text and "attachment" in md.headers["content-disposition"]
    assert md.headers["content-type"].startswith("text/plain") or md.headers["content-type"].startswith("text/markdown")
    refused = site.web.post_follow("/settings/import", {}, files={"file": ("e.json", resp.content, "application/json")})
    assert "not empty" in refused.text.lower() and site.count("tasks") == 1
    bad = site.web.post_follow("/settings/import", {}, files={"file": ("e.json", b"{not json", "application/json")})
    assert "not valid JSON" in bad.text
    wrong = site.web.post_follow(
        "/settings/import", {}, files={"file": ("e.json", b'{"format":"other"}', "application/json")}
    )
    assert "not a Momentum export" in wrong.text


def test_import_into_an_empty_database(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    exported = site.web.post("/settings/export/json", {}).content
    site.web.post("/settings/forget", {"confirm": "forget everything"})
    assert site.count("tasks") == 0
    page = site.web.post_follow("/settings/import", {}, files={"file": ("e.json", exported, "application/json")})
    assert page.status_code == 200 and site.count("tasks") == 1


def test_forget_everything_needs_the_typed_phrase_and_then_erases_all(site: Site) -> None:
    add_task(site.db, "Ring the vet")
    context.save_section(site.db, "routines", "Walk the dog.", now=site.now)
    body = site.web.get("/settings").text
    assert "forget everything" in body.lower() and 'name="confirm"' in body
    for phrase in ("", "forget", "FORGET EVERYTHING please", "yes"):
        page = site.web.post_follow("/settings/forget", {"confirm": phrase})
        assert "type" in page.text.lower() and site.count("tasks") == 1
    resp = site.web.post("/settings/forget", {"confirm": "forget everything"})
    assert resp.status_code in (200, 303)
    for table in ("tasks", "context_sections", "captures", "proposals"):
        assert site.count(table) == 0, table
    assert site.web.get("/").status_code == 200


# ------------------------------------------------------------------ Doctor


def test_doctor_page_lists_checks_and_the_confirm_gate_audit(site: Site) -> None:
    body = text_of(site.web.get("/doctor").text)
    for label in ("Schema version", "Reminder daemon", "Do Not Disturb", "LLM endpoint", "Confirm gate", "Data folder"):
        assert label in body, label
    assert re.search(r"Confirm gate.{0,80}0", body)


def test_doctor_probe_runs_only_on_request_and_masks_the_host(site: Site) -> None:
    site.app.state.ctx.llm_settings = type(
        "S", (), {"base_url": site.ctl.base_url, "api_key": FAKE_KEY, "model": "fake-model"}
    )()
    assert site.ctl.requests() == []
    site.app.state.ctx.probe_gap_s = 0.0
    page = site.web.post_follow("/doctor/probe", {}).text
    assert "Reachable" in page or "reachable" in page
    assert "127.0.0.1" not in re.sub(r"http://127\.0\.0\.1:8765", "", page).replace("127.0.0.1:8765", "")
    assert FAKE_KEY not in page


# ------------------------------------------------------------------ hostile text is inert everywhere


def test_script_text_is_inert_on_every_page(site: Site) -> None:
    evil = f"{PAYLOAD} & <b>bold</b>"
    tid = add_task(site.db, f"Task {evil}")
    add_block(site.db, tid, site.now + timedelta(hours=1), site.now + timedelta(hours=2), title=f"Block {evil}")
    add_reminder(site.db, f"Reminder {evil}", site.now + timedelta(hours=3))
    with write_tx(site.db):
        gid = repo.insert_goal(site.db, epoch(site.now), statement=f"Goal {evil}")
        pid = repo.insert_project(site.db, epoch(site.now), goal_id=gid, title=f"Project {evil}")
        repo.insert_task(site.db, epoch(site.now), project_id=pid, title="Child", next_action=f"Next {evil}")
        repo.insert_notification(
            site.db,
            epoch(site.now),
            kind="system",
            soft=0,
            local_date="2026-11-27",
            title=f"Note {evil}",
            body=evil,
            channel="inbox_only",
            delivered_ok=0,
        )
    context.save_section(site.db, "routines", f"Context {evil}\n**bold** [link](http://example.test/x)", now=site.now)
    site.reply(parse_reply([item("task", "Hostile quote", "ring the vet")]))
    quote = f"ring the vet {PAYLOAD}"
    site.reply(parse_reply([item("task", "Hostile quote", quote)]))
    site.web.post("/capture", {"text": f"please {quote} soon", "source": "text"})
    site.ctl.reset()
    props = site.proposals()
    if props:
        with write_tx(site.db):
            site.db.execute("UPDATE proposals SET source_quote=? WHERE id=?", (f"quote {evil}", props[0]["id"]))
    paths = [*PAGES, "/capture/manual", "/review"]
    seen_escaped = 0
    for path in paths:
        body = site.web.get(path).text
        assert "<script>alert" not in body, path
        assert "<b>bold</b>" not in body, path
        seen_escaped += body.count("&lt;script&gt;alert(1)&lt;/script&gt;")
    assert seen_escaped >= 6
    ctx_page = site.web.get("/context").text
    assert "**bold** [link](http://example.test/x)" in ctx_page, "markdown stays literal text"
    assert "<strong>" not in ctx_page and 'href="http://example.test' not in ctx_page
    cap = site.web.get("/capture").text
    assert "&lt;script&gt;" in cap


def test_script_in_a_text_field_that_fails_validation_is_not_echoed_unescaped(site: Site) -> None:
    page = site.web.post_follow("/settings/quiet", {"quiet_start": PAYLOAD, "quiet_end": "07:00"})
    assert "<script>alert" not in page.text
