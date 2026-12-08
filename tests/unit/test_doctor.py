import json

import httpx
import pytest

from fake_llm.server import FakeLLMController
from momentum.cli import main
from momentum.doctor import probe_llm

KEY = "sk-" + "DOCTORKEY" * 4


def test_probe_reports_capabilities(fake_llm: str) -> None:
    report = probe_llm(fake_llm, api_key=KEY, model=None, gap_s=0.0)
    assert report.reachable
    assert report.models == ["fake-model"]
    assert report.chat_ok
    assert report.json_schema_ok
    assert report.usage_reported
    assert report.reasoning_accepted == ["none", "low", "medium", "high"]
    assert report.latency_ms is not None and report.latency_ms >= 0


def test_probe_detects_missing_capabilities(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.configure(supports_json_schema=False, report_usage=False)
    report = probe_llm(fake_llm_ctl.base_url, api_key=None, model="fake-model", gap_s=0.0)
    assert report.chat_ok and not report.json_schema_ok and not report.usage_reported


def test_probe_unreachable_endpoint_is_reported_not_raised() -> None:
    report = probe_llm("http://127.0.0.1:1", api_key=KEY, model=None, gap_s=0.0, timeout_s=2.0)
    assert not report.reachable
    assert report.error
    assert KEY not in report.error


def test_cli_doctor_llm_prints_table_and_never_the_key(
    fake_llm: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_API_KEY", KEY)
    code = main(["doctor", "--llm", "--base-url", fake_llm, "--gap", "0"])
    out = capsys.readouterr()
    assert code == 0
    assert "json_schema" in out.out and "supported" in out.out
    assert "reasoning_effort" in out.out and "latency" in out.out.lower()
    assert KEY not in out.out + out.err


def test_cli_doctor_without_llm_flag_does_not_use_network(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["doctor"]) == 0
    assert "python" in capsys.readouterr().out.lower()


def test_cli_stubs_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    for sub in ("init", "setup-voice"):
        assert main([sub]) == 2
        assert "not implemented yet" in capsys.readouterr().err


def test_cli_help_works(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        main(["--help"])
    assert info.value.code == 0
    assert "doctor" in capsys.readouterr().out


def test_probe_handles_servers_that_think_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "thinking-model"}]})
        body = json.loads(request.content)
        # The default reasoning consumed the tiny completion budget on the real server.
        content = '{"ok": true}' if body.get("reasoning_effort") == "none" else ""
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                       "usage": {"prompt_tokens": 20}})

    monkeypatch.setattr("momentum.doctor.httpx.Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    report = probe_llm("http://127.0.0.1:8080/v1", api_key=None, model="thinking-model", gap_s=0)
    assert report.chat_ok
    assert report.json_schema_ok


def test_probe_still_supports_servers_without_reasoning_parameter(fake_llm_ctl: FakeLLMController) -> None:
    fake_llm_ctl.configure(accepted_reasoning=[])
    report = probe_llm(fake_llm_ctl.base_url, api_key=None, model="fake-model", gap_s=0)
    assert report.chat_ok
    assert report.json_schema_ok
    assert report.reasoning_accepted == []
