"""Standing context sections (versions, cap, secret scan), settings, availability and context_intake."""

from __future__ import annotations

import pytest
from svc_helpers import GATED, Env

from momentum import safety
from momentum.db import repo
from momentum.services import context, proposals


def test_sections_have_versions_history_and_restore(env: Env) -> None:
    context.save_section(env.db, "routines", "Gym on Tuesdays", now=env.now)
    context.save_section(env.db, "routines", "Gym on Tuesdays and Thursdays", now=env.now)
    (section,) = context.get_sections(env.db)
    assert (section.section, section.body, section.version) == ("routines", "Gym on Tuesdays and Thursdays", 2)
    history = context.get_history(env.db, "routines")
    assert [(h["version"], h["body"]) for h in history] == [(1, "Gym on Tuesdays")]
    context.restore_version(env.db, "routines", 1, now=env.now)
    (section,) = context.get_sections(env.db)
    assert section.body == "Gym on Tuesdays" and section.version == 3
    assert [h["version"] for h in context.get_history(env.db, "routines")] == [1, 2]
    users = repo.list_audit_log(env.db, table_name="context_sections")
    assert users and {a["actor"] for a in users} == {"user"}


def test_section_cap_is_8000_characters(env: Env) -> None:
    context.save_section(env.db, "other", "x" * 8000, now=env.now)
    with pytest.raises(ValueError, match="8,000"):
        context.save_section(env.db, "other", "x" * 8001, now=env.now)
    with pytest.raises(ValueError, match="section"):
        context.save_section(env.db, "diary", "hello", now=env.now)
    assert context.get_sections(env.db)[0].version == 1


def test_secrets_are_refused_without_being_echoed_or_stored(env: Env) -> None:
    secret = "the wifi password is hunter2hunter2"
    with pytest.raises(context.SecretFound) as err:
        context.save_section(env.db, "other", secret, now=env.now)
    assert "hunter2hunter2" not in str(err.value) and "password" in " ".join(err.value.rules)
    assert env.count("context_sections") == 0 and env.count("settings") == 0


def test_delete_section_keeps_history(env: Env) -> None:
    context.save_section(env.db, "values", "Honesty", now=env.now)
    context.delete_section(env.db, "values", now=env.now)
    assert context.get_sections(env.db) == []
    assert [h["body"] for h in context.get_history(env.db, "values")] == ["Honesty"]


def test_settings_defaults_and_validation(env: Env) -> None:
    s = context.get_settings(env.db)
    assert (s.quiet_start, s.quiet_end, s.load_cap_min, s.nudge_budget, s.buffer_default) == (
        "21:30",
        "08:00",
        300,
        6,
        1.3,
    )
    context.set_quiet_hours(env.db, "22:00", "07:00", now=env.now)
    context.set_load_cap(env.db, 240, now=env.now)
    context.set_nudge_budget(env.db, 4, now=env.now)
    s = context.get_settings(env.db)
    assert (s.quiet_start, s.quiet_end, s.load_cap_min, s.nudge_budget) == ("22:00", "07:00", 240, 4)
    for bad in (
        lambda: context.set_quiet_hours(env.db, "25:00", "07:00", now=env.now),
        lambda: context.set_load_cap(env.db, 5, now=env.now),
        lambda: context.set_nudge_budget(env.db, -1, now=env.now),
    ):
        with pytest.raises(ValueError, match="must"):
            bad()


def test_part_of_day_prefs_and_current_zone(env: Env) -> None:
    assert context.get_prefs(env.db).part_of_day_times["afternoon"] == "14:00"
    context.set_part_of_day(env.db, {"afternoon": "15:30"}, now=env.now)
    prefs = context.get_prefs(env.db)
    assert prefs.part_of_day_times["afternoon"] == "15:30" and prefs.part_of_day_times["morning"] == "09:00"
    with pytest.raises(ValueError, match="HH:MM"):
        context.set_part_of_day(env.db, {"afternoon": "late"}, now=env.now)
    with pytest.raises(ValueError, match="part of day"):
        context.set_part_of_day(env.db, {"brunch": "11:00"}, now=env.now)
    assert context.get_current_tz(env.db, "UTC") == "UTC"
    context.set_current_tz(env.db, "Europe/Berlin", now=env.now)
    assert context.get_current_tz(env.db, "UTC") == "Europe/Berlin"
    with pytest.raises(ValueError, match="zone"):
        context.set_current_tz(env.db, "Mars/Base", now=env.now)


def test_availability_replace_and_validate(env: Env) -> None:
    context.set_availability(
        env.db, [{"weekday": 0, "start": "09:00", "end": "12:00", "kind": "focus_high"}], now=env.now
    )
    context.set_availability(
        env.db,
        [
            {"weekday": 1, "start": "08:00", "end": "17:00", "kind": "work"},
            {"weekday": 1, "start": "22:00", "end": "23:59", "kind": "quiet", "tz": "UTC"},
        ],
        now=env.now,
    )
    rows = context.get_availability(env.db)
    assert [(r["weekday"], r["start_local"], r["kind"], r["tz"]) for r in rows] == [
        (1, "08:00", "work", None),
        (1, "22:00", "quiet", "UTC"),
    ]
    for bad in (
        {"weekday": 7, "start": "09:00", "end": "10:00", "kind": "work"},
        {"weekday": 1, "start": "10:00", "end": "09:00", "kind": "work"},
        {"weekday": 1, "start": "09:00", "end": "10:00", "kind": "party"},
    ):
        with pytest.raises(ValueError, match="availability"):
            context.set_availability(env.db, [bad], now=env.now)
    assert len(context.get_availability(env.db)) == 2, "a bad replacement changes nothing"


def intake_reply(updates: list[dict[str, str]], **extra: object) -> dict[str, object]:
    return {"updates": updates, "questions": [], **extra}


def test_context_intake_makes_context_update_proposals_only(env: Env) -> None:
    text = "I go to the gym on Tuesdays and Thursdays"
    env.reply(intake_reply([{"section": "routines", "text": "Gym on Tuesdays and Thursdays", "source_quote": text}]))
    out = context.context_intake(env.db, text, "text", env.tz, env.now, env.llm)
    assert out.status == "proposed" and len(out.proposal_ids) == 1
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert (p.kind, p.origin) == ("context_update", "capture") and p.payload["section"] == "routines"
    assert env.count("context_sections") == 0 and all(env.count(t) == 0 for t in GATED)
    proposals.accept(env.db, p.id, now=env.now)
    assert "Gym on Tuesdays and Thursdays" in context.get_sections(env.db)[0].body
    cap = repo.get_capture(env.db, out.capture_id)
    assert cap is not None and cap["raw_text"] == text


def test_context_intake_skips_private_text_and_holds_crisis(env: Env) -> None:
    secret = "my door code is 4821 and I walk the dog daily"
    env.reply(
        intake_reply(
            [{"section": "other", "text": "Door code 4821", "source_quote": "my door code is 4821"}],
            skipped_private=True,
        )
    )
    out = context.context_intake(env.db, secret, "text", env.tz, env.now, env.llm)
    assert out.proposal_ids == [] and any("private" in n for n in out.notices)
    crisis = context.context_intake(env.db, "I want to kill myself", "text", env.tz, env.now, env.llm)
    assert crisis.status == "safety_hold" and crisis.message == safety.crisis_copy("US").text
    assert len(env.chat_requests()) == 1
