"""LLM client: output cleaning, response_format fallback, retry, backoff, secrets, logging, rows."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from llm_helpers import ALL_REASONING, FAKE_KEY, Rig, item, parse_reply

from momentum.config import LLMSettings
from momentum.db import repo
from momentum.llm import schemas
from momentum.llm.client import LLMClient, capability_mode, clean_reply, db_recorder, parse_json_reply

MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "USERMARKER-123 hello"}]
SCHEMA = schemas.json_schema_for("parse_capture")
GOOD = parse_reply([item()])


def call(rig: Rig, task: str = "parse_capture", **kw: Any) -> Any:
    return rig.client.complete_json(task, MSGS, SCHEMA, kw.pop("max_tokens", 1800), kw.pop("reasoning", "none"), **kw)


# ---------------------------------------------------------------- cleaning table (changelog 1-4)

CLEAN_CASES: list[tuple[str, dict[str, Any] | None]] = [
    ('reasoning...</think>\n{"a":1}', {"a": 1}),
    ('x</think>y</think>{"a":1}', {"a": 1}),
    ('```json\n{"a":1}\n```', {"a": 1}),
    ('```\n{"a":1}\n```', {"a": 1}),
    ('{"a":1} {"a":2}', {"a": 1}),
    ('{"a":1}\nPlan: do the thing {not json}', {"a": 1}),
    ('Sure, here is the JSON you asked for: {"a":1}', {"a": 1}),
    ('{"a":"}{"}', {"a": "}{"}),
    ('{"a":"say \\"}\\" now"}', {"a": 'say "}" now'}),
    ('{"a":{"b":{"c":[1,{"d":2}]}}} trailing', {"a": {"b": {"c": [1, {"d": 2}]}}}),
    ('  \ufeff\n {"a":1}  ', {"a": 1}),
    ('{see below} {"a":1}', {"a": 1}),
    (
        'I think the user wants two items.\n</think>\n{"items":[],"questions":[]}\n{"items":[],"questions":[]}',
        {"items": [], "questions": []},
    ),
    ('{"items":[{"kind":"task"', None),
    ('{"items":[{"kind":"task"}', None),
    ('<think>never closed {"a":1}', None),
    ("no braces at all", None),
    ("only {not json} here", None),
    ("", None),
    ("[1,2,3]", None),
]


@pytest.mark.parametrize(("raw", "expected"), CLEAN_CASES)
def test_clean_table(raw: str, expected: dict[str, Any] | None) -> None:
    cleaned = clean_reply(raw)
    if expected is None:
        assert cleaned is None
        assert parse_json_reply(raw) is None
    else:
        assert cleaned is not None
        assert json.loads(cleaned) == expected
        assert parse_json_reply(raw) == expected


def test_prose_think_and_duplicated_json_still_parses(rig: Rig) -> None:
    """ADDENDUM fact: a model that returns prose + </think> + duplicated JSON still parses."""
    body = json.dumps(GOOD)
    rig.reply(f"Let me think about the note first.\n</think>\n{body}\n{body}")
    result = call(rig)
    assert result.outcome == "ok"
    assert result.data is not None and result.data["items"][0]["title"] == "Ring the vet"
    assert len(rig.requests()) == 1


# ---------------------------------------------------------------- retry once, then invalid


def test_truncated_reply_triggers_one_retry_with_errors(rig: Rig) -> None:
    rig.reply({"content": '{"items":[{"kind":"task"', "finish_reason": "length"}, GOOD)
    result = call(rig)
    assert result.outcome == "ok_after_retry"
    assert result.data is not None
    reqs = rig.requests()
    assert len(reqs) == 2
    retry_text = reqs[1]["messages"][-1]["content"]
    assert reqs[1]["messages"][-1]["role"] == "user"
    assert "cut off" in retry_text.lower() or "truncated" in retry_text.lower()
    assert reqs[1]["messages"][:2] == reqs[0]["messages"][:2]


def test_two_bad_replies_end_invalid_never_a_third_call(rig: Rig) -> None:
    rig.reply('{"items":[{"kind":"task"', "still not json at all", sticky=True)
    result = call(rig)
    assert result.outcome == "invalid"
    assert result.data is None
    assert len(rig.requests()) == 2


def test_schema_errors_are_appended_without_echoing_the_bad_reply(rig: Rig) -> None:
    bad = parse_reply([item(kind="delete_everything", title="SECRETPAYLOAD-77")])
    rig.reply(bad, GOOD)
    result = call(rig)
    assert result.outcome == "ok_after_retry"
    retry_text = rig.requests()[1]["messages"][-1]["content"]
    assert "kind" in retry_text
    assert "SECRETPAYLOAD-77" not in retry_text
    assert "delete_everything" not in retry_text


def test_schema_invalid_twice_is_invalid(rig: Rig) -> None:
    rig.reply({"items": "nope"}, sticky=True)
    result = call(rig)
    assert result.outcome == "invalid" and result.data is None
    assert len(rig.requests()) == 2


def test_semantic_check_triggers_the_retry_once(rig: Rig) -> None:
    rig.reply(GOOD, sticky=True)
    seen: list[dict[str, Any]] = []

    def check(data: dict[str, Any]) -> list[str]:
        seen.append(data)
        return ["quote 0 is not in the note"]

    result = call(rig, check=check)
    assert result.outcome == "ok_after_retry"
    assert result.data is not None  # the caller's validators decide what to drop; no third call
    assert len(rig.requests()) == 2
    assert "quote 0 is not in the note" in rig.requests()[1]["messages"][-1]["content"]
    assert len(seen) == 2


def test_reply_omitting_optional_keys_validates(rig: Rig) -> None:
    """Prompts omit null fields: when, due, safety and flag may all be missing (changelog 6)."""
    rig.reply({"items": [{"kind": "task", "title": "Ring the vet", "source_quote": "ring the vet"}], "questions": []})
    result = call(rig)
    assert result.outcome == "ok"
    assert result.data is not None
    assert "when" not in result.data["items"][0] or result.data["items"][0]["when"] is None


# ---------------------------------------------------------------- response_format fallback


def fmt_types(rig: Rig) -> list[str | None]:
    return [(r.get("response_format") or {}).get("type") for r in rig.requests()]


def test_strict_json_schema_is_sent_first_and_optional_keys_are_not_required(rig: Rig) -> None:
    rig.reply(GOOD)
    call(rig)
    fmt = rig.requests()[0]["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["strict"] is True
    text = json.dumps(fmt["json_schema"]["schema"])
    assert '"required"' in text
    defs = fmt["json_schema"]["schema"].get("$defs", {})
    item_def = defs.get("Item", {})
    for optional in ("when", "due", "recurrence", "estimate_minutes"):
        assert optional not in item_def.get("required", [])
    assert "safety" not in fmt["json_schema"]["schema"].get("required", [])
    assert "flag" not in fmt["json_schema"]["schema"].get("required", [])


def test_response_format_fallback_order(rig: Rig) -> None:
    rig.ctl.configure(supports_json_schema=False)
    rig.reply(GOOD, GOOD, sticky=True)
    assert call(rig).outcome == "ok"
    assert fmt_types(rig) == ["json_schema", "json_object"]
    call(rig)  # the downgrade is remembered
    assert fmt_types(rig) == ["json_schema", "json_object", "json_object"]


def test_fallback_reaches_prompt_only(rig: Rig) -> None:
    rig.ctl.configure(supports_json_schema=False, supports_json_object=False)
    rig.reply(GOOD, sticky=True)
    assert call(rig).outcome == "ok"
    assert fmt_types(rig) == ["json_schema", "json_object", None]
    last = rig.requests()[-1]
    system = "\n".join(m["content"] for m in last["messages"] if m["role"] == "system")
    assert "JSON" in system and "items" in system  # the schema is put in the prompt
    assert "USERMARKER-123" not in system


def test_configured_start_mode_json_object(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(response_format="json_object")
    rig.reply(GOOD)
    call(rig)
    assert fmt_types(rig) == ["json_object"]


def test_configured_start_mode_prompt_only(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(response_format="prompt")
    rig.reply(GOOD)
    call(rig)
    assert fmt_types(rig) == [None]


# ---------------------------------------------------------------- request shape


def test_defaults_reasoning_none_temperature_zero_and_max_tokens(rig: Rig) -> None:
    rig.reply(GOOD)
    call(rig, max_tokens=1234)
    body = rig.requests()[0]
    assert body["reasoning_effort"] == "none"
    assert body["temperature"] == 0
    assert body["max_tokens"] == 1234
    assert body["model"] == "fake-model"


def test_per_task_reasoning_override_from_config(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(reasoning_overrides={"decompose_goal": "low"})
    rig.reply(GOOD, sticky=True)
    rig.client.complete_json("decompose_goal", MSGS, schemas.json_schema_for("decompose_goal"), 1200, "none")
    rig.client.complete_json("rank_today", MSGS, schemas.json_schema_for("rank_today"), 200, "none")
    efforts = [r["reasoning_effort"] for r in rig.requests()]
    assert efforts[0] == "low"
    assert efforts[-1] == "none"


def test_rejected_reasoning_effort_is_dropped_once(rig: Rig) -> None:
    rig.ctl.configure(accepted_reasoning=["low"])
    rig.reply(GOOD)
    result = call(rig)
    assert result.outcome == "ok"
    reqs = rig.requests()
    assert "reasoning_effort" in reqs[0] and "reasoning_effort" not in reqs[1]


def test_authorization_header_only_with_key(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.reply(GOOD)
    call(rig)
    assert [r["authorization_present"] for r in rig.ctl.requests() if r["path"].endswith("completions")] == [True]
    rig2 = make_rig(api_key=None)
    rig2.ctl.reset()
    rig2.reply(GOOD)
    call(rig2)
    assert [r["authorization_present"] for r in rig2.ctl.requests() if r["path"].endswith("completions")] == [False]


@pytest.mark.parametrize("suffix", ["", "/", "/v1", "/v1/"])
def test_base_url_with_or_without_v1(make_rig: Callable[..., Rig], ctl: Any, suffix: str) -> None:
    rig = make_rig(base_url=ctl.base_url + suffix)
    rig.reply(GOOD)
    assert call(rig).outcome == "ok"
    paths = [r["path"] for r in ctl.requests()]
    assert paths == ["/v1/chat/completions"]


def test_trust_env_is_off(make_rig: Callable[..., Rig], monkeypatch: pytest.MonkeyPatch) -> None:
    rig = make_rig()
    rig.reply(GOOD)  # queued first: the test harness's own httpx calls would honour the proxy variables
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    assert call(rig).outcome == "ok"


def test_from_settings(ctl: Any) -> None:
    client = LLMClient.from_settings(LLMSettings(base_url=ctl.base_url, api_key=FAKE_KEY, model="m1"), gap_s=0)
    assert "m1" in repr(client)
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        LLMClient.from_settings(LLMSettings())


def test_defaults_match_the_plan() -> None:
    client = LLMClient(base_url="http://127.0.0.1:1", api_key=None, model="m")
    assert client.timeout_s == 180.0
    assert client.gap_s == 1.0
    assert client.backoff_s == (2.0, 8.0)


# ---------------------------------------------------------------- HTTP failures


def test_429_backoff_2_then_8_then_ok(rig: Rig) -> None:
    rig.reply({"status": 429}, {"status": 429}, GOOD)
    result = call(rig)
    assert result.outcome == "ok"
    assert rig.sleeps == [2.0, 8.0]
    assert len(rig.requests()) == 3


def test_429_three_times_fails_http_error(rig: Rig) -> None:
    rig.reply({"status": 429}, sticky=True)
    result = call(rig)
    assert result.outcome == "http_error" and result.data is None
    assert rig.sleeps == [2.0, 8.0]
    assert len(rig.requests()) == 3


def test_5xx_backoff_then_fail(rig: Rig) -> None:
    rig.ctl.set_mode("http_500")
    result = call(rig)
    assert result.outcome == "http_error"
    assert rig.sleeps == [2.0, 8.0]
    assert len(rig.requests()) == 3


def test_503_then_ok(rig: Rig) -> None:
    rig.reply({"status": 503}, GOOD)
    assert call(rig).outcome == "ok"
    assert rig.sleeps == [2.0]


def test_other_4xx_is_not_retried(rig: Rig) -> None:
    rig.reply({"status": 401}, sticky=True)
    result = call(rig)
    assert result.outcome == "http_error"
    assert rig.sleeps == []
    assert len(rig.requests()) == 1


def test_timeout_outcome(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(timeout_s=0.1)
    rig.ctl.set_mode("slow", delay_s=1.0)
    rig.reply(GOOD)
    result = call(rig)
    assert result.outcome == "timeout" and result.data is None


def test_malformed_http_body_is_http_error(make_rig: Callable[..., Rig]) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>not the api</html>"))
    rig = make_rig(transport=transport)
    assert call(rig).outcome == "http_error"


def test_missing_choices_is_http_error(make_rig: Callable[..., Rig]) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"id": "x"}))
    rig = make_rig(transport=transport)
    assert call(rig).outcome == "http_error"


# ---------------------------------------------------------------- pacing


def test_one_second_gap_between_calls_uses_injected_clock(make_rig: Callable[..., Rig]) -> None:
    now = [100.0]
    rig = make_rig(gap_s=1.0, monotonic=lambda: now[0])
    rig.reply(GOOD, sticky=True)
    call(rig)
    assert rig.sleeps == []  # the first call never waits
    call(rig)
    assert rig.sleeps == [pytest.approx(1.0)]
    now[0] += 0.4
    call(rig)
    assert rig.sleeps[-1] == pytest.approx(0.6, abs=0.01)


def test_concurrency_is_one(make_rig: Callable[..., Rig]) -> None:
    active = 0
    peak = 0
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        body = {"choices": [{"message": {"content": json.dumps(GOOD)}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body)

    rig = make_rig(transport=httpx.MockTransport(handler))
    threads = [threading.Thread(target=call, args=(rig,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1


# ---------------------------------------------------------------- key handling and logging


def test_key_never_in_str_repr_logs_or_errors(
    make_rig: Callable[..., Rig], caplog: pytest.LogCaptureFixture, db: Any
) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach host with {FAKE_KEY}")

    rig = make_rig(transport=httpx.MockTransport(boom), recorder=db_recorder(db))
    caplog.set_level(logging.DEBUG)
    result = call(rig)
    assert result.outcome == "http_error"
    assert FAKE_KEY not in str(rig.client) and FAKE_KEY not in repr(rig.client)
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in result.raw
    for row in repo.list_llm_calls(db):
        assert FAKE_KEY not in " ".join(str(v) for v in tuple(row))


def test_key_not_in_server_error_logs(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig.reply({"status": 500}, sticky=True)
    call(rig)
    assert FAKE_KEY not in caplog.text


def test_no_body_logging_by_default(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig.reply(GOOD)
    call(rig)
    assert "USERMARKER-123" not in caplog.text
    assert "Ring the vet" not in caplog.text


def test_body_logging_only_when_enabled(make_rig: Callable[..., Rig], caplog: pytest.LogCaptureFixture) -> None:
    rig = make_rig(log_bodies=True)
    caplog.set_level(logging.DEBUG)
    rig.reply(GOOD)
    call(rig)
    assert "USERMARKER-123" in caplog.text
    assert FAKE_KEY not in caplog.text


# ---------------------------------------------------------------- secrets in the raw reply


def test_secret_in_raw_reply_is_never_returned_stored_or_logged(
    make_rig: Callable[..., Rig], db: Any, caplog: pytest.LogCaptureFixture
) -> None:
    leaked = "sk-" + "Ab3d" * 8
    rig = make_rig(recorder=db_recorder(db), log_bodies=True)
    caplog.set_level(logging.DEBUG)
    rig.reply(parse_reply([item(title=f"Use {leaked}", quote="ring the vet")]))
    result = call(rig)
    assert leaked not in result.raw
    assert "[REDACTED]" in result.raw
    assert leaked not in caplog.text
    for row in repo.list_llm_calls(db):
        assert leaked not in " ".join(str(v) for v in tuple(row))


def test_password_style_secret_in_raw_reply_is_redacted(rig: Rig) -> None:
    rig.reply(
        {
            "updates": [{"section": "other", "text": "The login password is example-password-00", "source_quote": "x"}],
            "questions": [],
        }
    )
    result = rig.client.complete_json("context_intake", MSGS, schemas.json_schema_for("context_intake"), 900, "none")
    assert "example-password-00" not in result.raw


# ---------------------------------------------------------------- llm_calls rows


def test_every_call_writes_one_row_without_bodies(make_rig: Callable[..., Rig], db: Any) -> None:
    rig = make_rig(recorder=db_recorder(db))
    rig.reply(GOOD)
    call(rig)
    rows = repo.list_llm_calls(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["task"] == "parse_capture"
    assert row["model"] == "fake-model"
    assert row["reasoning"] == "none"
    assert row["outcome"] == "ok"
    assert row["prompt_tokens"] > 0 and row["completion_tokens"] > 0
    assert row["latency_ms"] >= 0
    blob = " ".join(str(v) for v in tuple(row))
    assert "USERMARKER-123" not in blob and "Ring the vet" not in blob


def test_retry_writes_one_row_with_summed_tokens(make_rig: Callable[..., Rig], db: Any) -> None:
    rig = make_rig(recorder=db_recorder(db))
    rig.reply("{broken", GOOD)
    call(rig)
    rows = repo.list_llm_calls(db)
    assert len(rows) == 1 and rows[0]["outcome"] == "ok_after_retry"
    one_call_tokens = rig.requests()
    assert len(one_call_tokens) == 2
    assert rows[0]["prompt_tokens"] > 0


@pytest.mark.parametrize(
    ("script", "outcome"),
    [([{"status": 500}], "http_error"), (["{nope", "{nope"], "invalid")],
)
def test_failures_are_recorded(make_rig: Callable[..., Rig], db: Any, script: list[Any], outcome: str) -> None:
    rig = make_rig(recorder=db_recorder(db))
    rig.reply(*script, sticky=True)
    call(rig)
    rows = repo.list_llm_calls(db)
    assert [r["outcome"] for r in rows] == [outcome]


def test_reasoning_values_constant() -> None:
    assert "none" in ALL_REASONING


def test_capability_mode_from_the_doctor_probe(make_rig: Callable[..., Rig]) -> None:
    assert capability_mode(True) == "json_schema"
    assert capability_mode(None) == "json_schema"
    assert capability_mode(False) == "json_object"
    rig = make_rig(response_format=capability_mode(False))
    rig.reply(GOOD)
    call(rig)
    assert fmt_types(rig) == ["json_object"]
