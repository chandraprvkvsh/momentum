"""The client against the P0 fake server's own contract: fixture ids and the built-in failure modes."""

from __future__ import annotations

from typing import Any

from llm_helpers import Rig

from momentum.llm import schemas

SCHEMA = schemas.json_schema_for("parse_capture")


def call(rig: Rig, fixture: str = "p2_parse_basic", task: str = "parse_capture") -> Any:
    messages = [
        {"role": "system", "content": f"fixture_id: {fixture}\nYou extract items."},
        {"role": "user", "content": "phone the plumber at 3pm"},
    ]
    schema = schemas.json_schema_for(task)
    return rig.client.complete_json(task, messages, schema, 1800, "none")


def test_fixture_by_id_round_trips_through_the_client(rig: Rig) -> None:
    result = call(rig)
    assert result.outcome == "ok" and result.data is not None
    assert result.data["items"][0]["when"] == {"type": "relative_day", "days": 0, "time": "15:00"}
    assert result.usage.prompt_tokens and result.usage.completion_tokens


def test_weekly_fixture(rig: Rig) -> None:
    result = call(rig, "p2_weekly_basic", "weekly_review")
    assert result.outcome == "ok" and result.data == {"summary": "7 of 11 planned items done.", "suggestions": []}


def test_invalid_once_mode_gives_ok_after_retry(rig: Rig) -> None:
    rig.ctl.set_mode("invalid_once")
    result = call(rig)
    assert result.outcome == "ok_after_retry" and result.data is not None
    assert len(rig.requests()) == 2


def test_invalid_always_mode_gives_invalid(rig: Rig) -> None:
    rig.ctl.set_mode("invalid_always")
    result = call(rig)
    assert result.outcome == "invalid" and result.data is None and len(rig.requests()) == 2


def test_http_429_mode_backs_off_then_fails(rig: Rig) -> None:
    rig.ctl.set_mode("http_429")
    result = call(rig)
    assert result.outcome == "http_error" and rig.sleeps == [2.0, 8.0]


def test_missing_fixture_is_a_clean_http_error(rig: Rig) -> None:
    result = call(rig, "no_such_fixture")
    assert result.outcome == "http_error" and result.data is None


def test_server_without_usage_still_works(rig: Rig) -> None:
    rig.ctl.configure(report_usage=False)
    result = call(rig)
    assert result.outcome == "ok" and result.usage.prompt_tokens is None
