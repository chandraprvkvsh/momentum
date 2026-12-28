"""`<app> doctor`: environment checks and an OpenAI-compatible endpoint capability probe (shared by the apps).

The API key is only ever sent as a Bearer header. It is never printed, and it is removed
from any error text that gets reported.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TextIO

import httpx

__all__ = ["REASONING_VALUES", "DoctorApp", "LLMReport", "api_root", "format_table", "probe_llm", "redact", "run_doctor"]


def redact(text: str, secrets: Iterable[str | None]) -> str:
    """Replace every secret occurrence in `text` with ***."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


class _LLMSettings(Protocol):  # read-only: the apps pass frozen dataclasses
    @property
    def base_url(self) -> str | None: ...
    @property
    def api_key(self) -> str | None: ...
    @property
    def model(self) -> str | None: ...


@dataclass(frozen=True)
class DoctorApp:
    """What `run_doctor` needs from an app (injected, so this module imports nothing app-specific)."""

    name: str
    """Display name printed on the first line, e.g. "Momentum"."""
    version: str
    config_dir: Callable[[], Path]
    data_dir: Callable[[], Path]
    load_llm_settings: Callable[[], _LLMSettings]
    config_error: type[Exception]
    """Raised by `load_llm_settings` for a bad config; reported as `error: ...`, exit code 1."""

REASONING_VALUES = ("none", "minimal", "low", "medium", "high")
_PROBE_SYSTEM = 'fixture_id: doctor_probe\nYou are a connectivity probe. Reply with the JSON object {"ok": true}.'
_PROBE_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "probe",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    },
}


@dataclass
class LLMReport:
    base_url: str
    reachable: bool = False
    models: list[str] = field(default_factory=list)
    model_used: str | None = None
    chat_ok: bool = False
    json_schema_ok: bool = False
    usage_reported: bool = False
    reasoning_accepted: list[str] = field(default_factory=list)
    latency_ms: int | None = None
    error: str | None = None


def api_root(base_url: str) -> str:
    """Return the OpenAI-style root (ending in /v1). Accepts URLs with or without /v1."""
    root = base_url.rstrip("/")
    return root if root.endswith("/v1") else f"{root}/v1"


def probe_llm(
    base_url: str,
    *,
    api_key: str | None,
    model: str | None,
    gap_s: float = 1.0,
    timeout_s: float = 30.0,
) -> LLMReport:
    """Probe an endpoint. Never raises for endpoint problems; they are recorded in the report."""
    report = LLMReport(base_url=base_url)
    root = api_root(base_url)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    secrets = [api_key]
    first = True

    def pause() -> None:
        nonlocal first
        if not first and gap_s > 0:
            time.sleep(gap_s)
        first = False

    def chat(client: httpx.Client, **extra: Any) -> httpx.Response:
        pause()
        body = {
            "model": report.model_used or "unknown",
            "messages": [{"role": "system", "content": _PROBE_SYSTEM}, {"role": "user", "content": "ping"}],
            "max_tokens": 32,
            "reasoning_effort": "none",
            **extra,
        }
        response = client.post(f"{root}/chat/completions", json=body)
        # Baseline connectivity should not spend its tiny budget on thinking.
        # Older compatible servers may reject the optional field entirely.
        if "reasoning_effort" not in extra and response.status_code == 400 and "reasoning" in response.text.lower():
            pause()
            body.pop("reasoning_effort")
            response = client.post(f"{root}/chat/completions", json=body)
        return response

    try:
        with httpx.Client(headers=headers, timeout=timeout_s) as client:
            pause()
            resp = client.get(f"{root}/models")
            report.reachable = True
            if resp.status_code == 200:
                report.models = [str(m.get("id")) for m in resp.json().get("data", []) if isinstance(m, dict)]
            report.model_used = model or (report.models[0] if report.models else None)

            started = time.perf_counter()
            resp = chat(client)
            report.latency_ms = round((time.perf_counter() - started) * 1000)
            if resp.status_code == 200:
                payload = resp.json()
                report.chat_ok = bool(payload["choices"][0]["message"].get("content"))
                usage = payload.get("usage")
                report.usage_reported = isinstance(usage, dict) and bool(usage.get("prompt_tokens"))

            resp = chat(client, response_format=_PROBE_SCHEMA)
            if resp.status_code == 200:
                import json

                try:
                    content = resp.json()["choices"][0]["message"]["content"]
                    report.json_schema_ok = isinstance(json.loads(content), dict)
                except (ValueError, KeyError, IndexError, TypeError):
                    report.json_schema_ok = False

            for value in REASONING_VALUES:
                if chat(client, reasoning_effort=value).status_code == 200:
                    report.reasoning_accepted.append(value)
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        report.error = redact(f"{type(exc).__name__}: {exc}", secrets)
    return report


def format_table(report: LLMReport) -> str:
    def yn(flag: bool) -> str:
        return "supported" if flag else "NOT supported"

    rows = [
        ("endpoint", report.base_url),
        ("reachable", "yes" if report.reachable else "NO"),
        ("models listed", ", ".join(report.models[:5]) + (" ..." if len(report.models) > 5 else "") or "none"),
        ("model used", report.model_used or "unknown"),
        ("chat", "works" if report.chat_ok else "FAILED"),
        ("json_schema response_format", yn(report.json_schema_ok)),
        ("usage reported", "yes" if report.usage_reported else "no"),
        ("reasoning_effort accepted", ", ".join(report.reasoning_accepted) or "none"),
        ("latency (tiny chat)", f"{report.latency_ms} ms" if report.latency_ms is not None else "n/a"),
    ]
    if report.error:
        rows.append(("error", report.error))
    width = max(len(name) for name, _ in rows)
    lines = [f"{name.ljust(width)}  {value}" for name, value in rows]
    lines.append("")
    lines.append("UNVERIFIED by this probe: whether thinking tokens count against max_tokens.")
    return "\n".join(lines)


def run_doctor(
    app: DoctorApp,
    *,
    llm: bool,
    base_url: str | None,
    gap_s: float = 1.0,
    out: TextIO | None = None,
    err: TextIO | None = None,
    probe: Callable[..., LLMReport] | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    print(f"{app.name} {app.version}", file=out)
    print(f"python         {sys.version.split()[0]}", file=out)
    print(f"config dir     {app.config_dir()}", file=out)
    print(f"data dir       {app.data_dir()}", file=out)
    try:
        settings = app.load_llm_settings()
    except app.config_error as exc:
        print(f"error: {exc}", file=err)
        return 1
    print(f"LLM_BASE_URL   {'set' if settings.base_url else 'not set'}", file=out)
    print(f"LLM_API_KEY    {'set' if settings.api_key else 'not set'}", file=out)
    print(f"LLM_MODEL      {settings.model or 'not set'}", file=out)
    if not llm:
        return 0
    target = base_url or settings.base_url
    if not target:
        print("error: no endpoint; pass --base-url or set LLM_BASE_URL", file=err)
        return 1
    print("", file=out)
    report = (probe or probe_llm)(target, api_key=settings.api_key, model=settings.model, gap_s=gap_s)
    print(format_table(report), file=out)
    return 0 if report.reachable and report.chat_ok else 1
