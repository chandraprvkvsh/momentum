import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest

from fake_llm.server import FakeLLMController, start_fake_llm


def chat(base: str, *, system: str = "fixture_id: doctor_probe", user: str = "hi", **extra: object) -> httpx.Response:
    body = {
        "model": "fake-model",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        **extra,
    }
    return httpx.post(f"{base}/v1/chat/completions", json=body, timeout=10)


SCHEMA_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "probe", "strict": True, "schema": {"type": "object"}},
}


def test_models_endpoint(fake_llm: str) -> None:
    r = httpx.get(f"{fake_llm}/v1/models", timeout=10)
    assert r.status_code == 200
    assert r.json()["data"][0]["id"] == "fake-model"


def test_json_schema_mode_returns_fixture_as_content_with_usage(fake_llm: str) -> None:
    r = chat(fake_llm, response_format=SCHEMA_FORMAT)
    assert r.status_code == 200
    payload = r.json()
    assert json.loads(payload["choices"][0]["message"]["content"]) == {"ok": True}
    usage = payload["usage"]
    assert usage["prompt_tokens"] > 0 and usage["completion_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]


def test_fixture_selected_by_sha256_of_last_user_message(tmp_path: Path) -> None:
    text = "remind me to call Dana tomorrow"
    digest = hashlib.sha256(text.encode()).hexdigest()
    (tmp_path / f"{digest}.json").write_text('{"items": []}')
    server = start_fake_llm(fixtures_dir=tmp_path)
    try:
        r = chat(server.controller.base_url, system="plain system", user=text)
        assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"items": []}
        missing = chat(server.controller.base_url, system="plain system", user="unknown")
        assert missing.status_code == 404
    finally:
        server.stop()


def test_invalid_once_then_valid(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.set_mode("invalid_once")
    first = chat(fake_llm_ctl.base_url, response_format=SCHEMA_FORMAT).json()["choices"][0]["message"]["content"]
    second = chat(fake_llm_ctl.base_url, response_format=SCHEMA_FORMAT).json()["choices"][0]["message"]["content"]
    with pytest.raises(json.JSONDecodeError):
        json.loads(first)
    assert json.loads(second) == {"ok": True}


def test_invalid_always(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.set_mode("invalid_always")
    for _ in range(3):
        content = chat(fake_llm_ctl.base_url).json()["choices"][0]["message"]["content"]
        with pytest.raises(json.JSONDecodeError):
            json.loads(content)


def test_http_500_and_429(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.set_mode("http_500")
    assert chat(fake_llm_ctl.base_url).status_code == 500
    fake_llm_ctl.set_mode("http_429")
    r = chat(fake_llm_ctl.base_url)
    assert r.status_code == 429
    assert "retry-after" in r.headers


def test_slow_mode_delays(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.set_mode("slow", delay_s=0.4)
    start = time.perf_counter()
    assert chat(fake_llm_ctl.base_url).status_code == 200
    assert time.perf_counter() - start >= 0.35


def test_records_requests_without_auth_value(fake_llm_ctl: FakeLLMController) -> None:
    secret = "sk-" + "RECORDME" * 5
    httpx.post(
        f"{fake_llm_ctl.base_url}/v1/chat/completions",
        json={
            "messages": [{"role": "system", "content": "fixture_id: doctor_probe"}, {"role": "user", "content": "x"}],
            "max_tokens": 7,
        },
        headers={"Authorization": f"Bearer {secret}"},
        timeout=10,
    )
    recorded = fake_llm_ctl.requests()
    assert len(recorded) == 1
    assert recorded[0]["path"] == "/v1/chat/completions"
    assert recorded[0]["body"]["max_tokens"] == 7
    assert recorded[0]["authorization_present"] is True
    assert secret not in json.dumps(recorded)
    fake_llm_ctl.reset()
    assert fake_llm_ctl.requests() == []


def test_reasoning_effort_validation_and_capability_switches(fake_llm_ctl: FakeLLMController) -> None:
    base = fake_llm_ctl.base_url
    assert chat(base, reasoning_effort="low").status_code == 200
    assert chat(base, reasoning_effort="bogus").status_code == 400
    fake_llm_ctl.configure(supports_json_schema=False, report_usage=False)
    assert chat(base, response_format=SCHEMA_FORMAT).status_code == 400
    r = chat(base)
    assert r.status_code == 200 and "usage" not in r.json()


def test_mode_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_LLM_MODE", "http_500")
    server = start_fake_llm()
    try:
        assert chat(server.controller.base_url).status_code == 500
    finally:
        server.stop()


def test_server_binds_loopback_only(fake_llm: str) -> None:
    assert fake_llm.startswith("http://127.0.0.1:")
