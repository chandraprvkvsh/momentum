"""Live-run guards: caps, pacing inputs, redaction and the credential scan. No network is used."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from evals.llmrec import CapReached, CountingTransport, Meter, RecordingLLM, redact_nonce, scrub
from evals.report import SecretLeak, scan_output
from evals.run import main

from momentum.interfaces import LLMResult, Usage


class FakeInner:
    def __init__(self, raw: str = '{"items":[],"questions":[]}', used: int = 100) -> None:
        self.raw, self.used = raw, used

    def complete_json(self, task, messages, schema, max_tokens, reasoning, **kw):  # type: ignore[no-untyped-def]
        return LLMResult({"items": []}, self.raw, Usage(self.used, 0), "ok")


def test_counting_transport_stops_at_the_call_cap() -> None:
    meter = Meter(max_calls=2)
    inner = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    client = httpx.Client(transport=CountingTransport(inner, meter))
    assert client.get("http://127.0.0.1/a").status_code == 200
    assert client.get("http://127.0.0.1/b").status_code == 200
    with pytest.raises(CapReached):
        client.get("http://127.0.0.1/c")
    assert meter.http_calls == 2 and meter.exhausted


def test_token_cap_stops_further_requests() -> None:
    meter = Meter(max_tokens=150)
    inner = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    client = httpx.Client(transport=CountingTransport(inner, meter))
    llm = RecordingLLM(FakeInner(used=200), meter)
    llm.complete_json("parse_capture", [{"role": "user", "content": "x"}], {}, 10, "none")
    with pytest.raises(CapReached):
        client.get("http://127.0.0.1/a")


def test_recording_llm_redacts_nonce_and_secrets_and_flags_leaks() -> None:
    secret = "sk-" + "evaltestsecretvalue123456"
    llm = RecordingLLM(FakeInner(raw=f"echo {secret}"), Meter(), [secret])
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": f"<data nonce=abc123XYZ>note {secret}</data nonce=abc123XYZ>"},
    ]
    llm.complete_json("parse_capture", messages, {}, 10, "none")
    (call,) = llm.take_calls()
    text = json.dumps([call.messages, call.raw])
    assert secret not in text and "abc123XYZ" not in text and "nonce=<redacted>" in text
    assert call.leaked is True
    assert llm.take_calls() == []


def test_redaction_helpers() -> None:
    assert redact_nonce("<data nonce=Zx-9_a>") == "<data nonce=<redacted>>"
    assert scrub("abc secret def", ["secret", ""]) == "abc *** def"


def test_scan_output_finds_known_and_shaped_credentials(tmp_path: Path) -> None:
    (tmp_path / "clean.md").write_text("nothing to see", encoding="utf-8")
    assert scan_output(tmp_path, ["a-known-secret-value"]) == []
    (tmp_path / "leak.md").write_text("the value is a-known-secret-value", encoding="utf-8")
    (tmp_path / "shape.md").write_text("key sk-" + "abcdefghijklmnopqrstuvwx", encoding="utf-8")
    (tmp_path / "bearer.md").write_text("Authorization: Bearer " + "A" * 30, encoding="utf-8")
    found = scan_output(tmp_path, ["a-known-secret-value"])
    assert any(f.startswith("leak.md") for f in found)
    assert any(f.startswith("shape.md") for f in found)
    assert any(f.startswith("bearer.md") for f in found)
    assert all("a-known-secret-value" not in f for f in found), "the scan never prints the secret"


def test_secret_leak_error_carries_no_text() -> None:
    assert "value" not in str(SecretLeak("leak.md: contains a known credential value")).replace("credential value", "")


def test_live_mode_refuses_to_start_without_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--mode", "live", "--scenarios", "S03"])
    assert exc.value.code == 2
    assert "LLM_BASE_URL" in capsys.readouterr().err


def test_runner_rejects_unknown_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--mode", "fake", "--scenarios", "S99"]) == 2
    assert "unknown scenarios" in capsys.readouterr().err


def test_runner_lists_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--mode", "fake", "--list", "--scenarios", "S01,S10"]) == 0
    out = capsys.readouterr().out
    assert "S01" in out and "S10" in out and "S02" not in out
