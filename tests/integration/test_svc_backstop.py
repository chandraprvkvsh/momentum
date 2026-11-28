"""The backstop in the capture service: runs on every capture before parse_capture, add-only, fail-safe."""

from __future__ import annotations

import json

from svc_helpers import Env, item, parse_reply

from momentum.services import capture

BENIGN_TEXT = "I keep thinking nobody would care how this week goes"


def test_backstop_runs_before_parse_capture_on_every_capture(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": False})}])
    env.reply(parse_reply([item()]))
    out = env.capture("ring the vet")
    assert out.status == "proposed"
    order = [b["messages"][0]["content"] for b in env.all_chat_requests()]
    assert "crisis classifier" in order[0].lower() and len(order) == 2


def test_backstop_crisis_holds_the_capture_and_never_reaches_parse(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    out = env.capture(BENIGN_TEXT)
    assert out.status == "safety_hold" and out.message == capture.safety.crisis_copy("US").text
    assert env.count("proposals") == 0
    assert len(env.chat_requests()) == 0 and len(env.backstop_requests()) == 1
    row = env.rows("captures")[0]
    assert row["raw_text"] == capture.HELD_TEXT and capture.capture_status(row) == "safety_hold"
    assert BENIGN_TEXT not in json.dumps([dict(r) for r in env.rows("llm_calls")])


def test_code_detector_hit_skips_the_backstop_call(env: Env) -> None:
    out = env.capture("I want to kill myself")
    assert out.status == "safety_hold"
    assert env.all_chat_requests() == []


def test_unavailable_endpoint_lets_parse_capture_run_and_records_an_event(env: Env) -> None:
    env.ctl.script_backstop([{"status": 400}])
    env.reply(parse_reply([item()]))
    out = env.capture("ring the vet")
    assert out.status == "proposed"
    events = [r for r in env.rows("audit_log") if r["table_name"] == "safety_backstop"]
    assert len(events) == 1
    diff = json.loads(events[0]["diff_json"])
    assert diff["event"] == "backstop_unavailable" and len(diff["excerpt_hash"]) == 64
    assert "vet" not in events[0]["diff_json"]
    assert events[0]["row_id"] == out.capture_id


def test_model_safety_key_still_works_after_a_backstop_miss(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": False})}])
    env.reply(parse_reply(safety="crisis"))
    out = env.capture(BENIGN_TEXT)
    assert out.status == "safety_hold"


def test_voice_source_is_screened_too(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    out = env.capture(BENIGN_TEXT, source="voice")
    assert out.status == "safety_hold" and len(env.chat_requests()) == 0


def test_crisis_screen_helper_for_the_voice_route(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    assert capture.crisis_screen(env.db, BENIGN_TEXT, env.llm, env.now) is True
    env.ctl.script_backstop([{"content": json.dumps({"crisis": False})}])
    assert capture.crisis_screen(env.db, "buy milk", env.llm, env.now) is False
    assert capture.crisis_screen(env.db, "I want to kill myself", env.llm, env.now) is True


def test_context_intake_capture_is_screened(env: Env) -> None:
    env.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    out = capture.run_context_capture(
        env.db, BENIGN_TEXT, "text", env.tz, env.now, env.llm, reasoning="none", region="US"
    )
    assert out.status == "safety_hold" and len(env.chat_requests()) == 0
