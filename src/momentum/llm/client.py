"""LLM client: the `LLM` protocol over httpx (PLAN section 4.1, ADDENDUM-2 #3).

- One call at a time (a lock) with a gap between calls; 180 s timeout because a self-hosted model can be slow.
- `trust_env=False`; the key comes only from the caller, goes only into the Authorization header, and is
  redacted from every log line, exception text and database row.
- `reasoning_effort` defaults to "none" (a per-task override is allowed); `response_format` starts at strict
  json_schema and falls back to json_object, then to prompt-only, remembering the fallback.
- Output cleaning: everything up to the LAST `</think>` goes, code fences go, and the FIRST balanced JSON object
  wins (braces inside strings do not count). A truncated object is a failure, never a guess.
- Validation with the task's Pydantic model, ONE retry with the errors appended (never the bad reply), then outcome
  "invalid". HTTP 429/5xx back off 2 s then 8 s (injectable sleep), then fail.
- The whole raw reply is scanned for secrets before it is logged or returned; secrets are replaced by [REDACTED].
- Every call records one `llm_calls` row (no bodies) through the optional recorder.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from momentum.config import LLMSettings, redact
from momentum.db import repo
from momentum.doctor import api_root
from momentum.interfaces import ChatMessage, LLMOutcome, LLMResult, Usage
from momentum.llm import schemas
from momentum.llm.injection import redact_secrets

__all__ = ["CallRecord", "LLMClient", "capability_mode", "clean_reply", "db_recorder", "parse_json_reply"]

log = logging.getLogger("momentum.llm")

FormatMode = Literal["json_schema", "json_object", "prompt"]
_NEXT_MODE: dict[str, FormatMode] = {"json_schema": "json_object", "json_object": "prompt"}
_FORMAT_HINT = re.compile(r"response_format|json_schema|json_object|guided|grammar|schema", re.IGNORECASE)
_REASONING_HINT = re.compile(r"reasoning", re.IGNORECASE)
_FENCE = re.compile(r"```[A-Za-z0-9_-]*")


def capability_mode(json_schema_ok: bool | None) -> FormatMode:
    """Starting response_format from the doctor probe: supported -> json_schema, unsupported -> json_object.

    When the probe has not run (None) the client still starts at json_schema and falls back on the first refusal.
    """
    return "json_object" if json_schema_ok is False else "json_schema"


# --------------------------------------------------------------------------- output cleaning


def _balanced_end(text: str, start: int) -> int | None:
    depth, in_string, escaped = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return None


def clean_reply(raw: str) -> str | None:
    """The first balanced JSON object in the reply (after the last </think> and without code fences), or None."""
    text = raw
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    elif "<think>" in text:
        return None
    text = _FENCE.sub("", text.replace("﻿", ""))
    at = 0
    while True:
        start = text.find("{", at)
        if start < 0:
            return None
        end = _balanced_end(text, start)
        if end is None:
            return None  # truncated: never return an inner fragment
        candidate = text[start:end]
        try:
            parsed = json.loads(candidate)
        except ValueError:
            at = end
            continue
        if isinstance(parsed, dict):
            return candidate
        at = end


def parse_json_reply(raw: str) -> dict[str, Any] | None:
    cleaned = clean_reply(raw)
    if cleaned is None:
        return None
    data = json.loads(cleaned)
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- recording


@dataclass(frozen=True, slots=True)
class CallRecord:
    task: str
    model: str
    reasoning: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: int
    outcome: LLMOutcome
    error: str | None


Recorder = Callable[[CallRecord], None]


def db_recorder(
    conn: sqlite3.Connection | Callable[[], sqlite3.Connection], *, now: Callable[[], int] = lambda: int(time.time())
) -> Recorder:
    """A recorder that writes one `llm_calls` row per call. Pass a connection or a factory (one per thread)."""

    def record(rec: CallRecord) -> None:
        target = conn if isinstance(conn, sqlite3.Connection) else conn()
        repo.insert_llm_call(
            target,
            now(),
            task=rec.task,
            model=rec.model,
            reasoning=rec.reasoning,
            prompt_tokens=rec.prompt_tokens,
            completion_tokens=rec.completion_tokens,
            latency_ms=rec.latency_ms,
            outcome=rec.outcome,
            error=rec.error,
        )

    return record


# --------------------------------------------------------------------------- the client


@dataclass(slots=True)
class _Reply:
    status: int | None
    content: str = ""
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    outcome: LLMOutcome | None = None
    """Set when the HTTP exchange itself failed: http_error or timeout."""
    error: str | None = None


def _format_errors(exc: ValidationError) -> list[str]:
    return [f"{'.'.join(str(p) for p in e['loc']) or 'reply'}: {e['msg']}" for e in exc.errors()[:8]]


class LLMClient:
    """Structured-output client implementing `momentum.interfaces.LLM`."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        model: str,
        recorder: Recorder | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        gap_s: float = 1.0,
        timeout_s: float = 180.0,
        response_format: FormatMode = "json_schema",
        reasoning_overrides: Mapping[str, str] | None = None,
        log_bodies: bool = False,
        backoff_s: Sequence[float] = (2.0, 8.0),
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._root = api_root(base_url)
        self._key = api_key
        self.model = model
        self._recorder = recorder
        self._sleep = sleep
        self._monotonic = monotonic
        self.gap_s = gap_s
        self.timeout_s = timeout_s
        self.backoff_s = tuple(backoff_s)
        self._mode: FormatMode = response_format
        self._reasoning = dict(reasoning_overrides or {})
        self._log_bodies = log_bodies
        self._lock = threading.Lock()
        self._last_end: float | None = None
        self._bad_reasoning: set[str] = set()
        self._http = httpx.Client(timeout=timeout_s, trust_env=False, transport=transport)

    @classmethod
    def from_settings(cls, settings: LLMSettings, **kwargs: Any) -> LLMClient:
        if not settings.base_url:
            raise ValueError("LLM_BASE_URL is not set")
        if not settings.model:
            raise ValueError("LLM_MODEL is not set")
        return cls(base_url=settings.base_url, api_key=settings.api_key, model=settings.model, **kwargs)

    def __repr__(self) -> str:
        return (
            f"LLMClient(base_url={self._root!r}, model={self.model!r}, api_key={'<set>' if self._key else '<unset>'})"
        )

    __str__ = __repr__

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ public

    def complete_json(
        self,
        task: str,
        messages: Sequence[ChatMessage],
        schema: dict[str, Any],
        max_tokens: int,
        reasoning: str,
        *,
        check: Callable[[dict[str, Any]], Sequence[str]] | None = None,
    ) -> LLMResult:
        """Run one task. `check` returns semantic problems (for example untraced quotes) that earn the one retry."""
        with self._lock:
            return self._run(
                task, [dict(m) for m in messages], schema, max_tokens, self._reasoning.get(task, reasoning), check
            )

    # ------------------------------------------------------------------ internals

    def _scrub(self, text: str) -> str:
        return redact_secrets(redact(text, [self._key]))

    def _run(
        self,
        task: str,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        max_tokens: int,
        reasoning: str,
        check: Callable[[dict[str, Any]], Sequence[str]] | None,
    ) -> LLMResult:
        started = time.perf_counter()
        model_cls = schemas.TASK_MODELS.get(task)
        prompt_total: int | None = None
        completion_total: int | None = None
        raw = ""
        data: dict[str, Any] | None = None
        outcome: LLMOutcome = "invalid"
        error: str | None = None
        first_good: dict[str, Any] | None = None
        attempt_messages = messages

        for attempt in range(2):
            reply = self._exchange(task, attempt_messages, schema, max_tokens, reasoning)
            if reply.usage.prompt_tokens is not None:
                prompt_total = (prompt_total or 0) + reply.usage.prompt_tokens
            if reply.usage.completion_tokens is not None:
                completion_total = (completion_total or 0) + reply.usage.completion_tokens
            if reply.outcome is not None:
                if first_good is not None:  # the retry could not run: keep the first usable answer
                    data, outcome, error = first_good, "ok", None
                else:
                    data, outcome, error = None, reply.outcome, reply.error
                break
            raw = self._scrub(reply.content)
            if self._log_bodies:
                log.debug("llm reply task=%s body=%s", task, raw)
            parsed = parse_json_reply(reply.content)
            problems: list[str]
            candidate: dict[str, Any] | None = None
            if parsed is None:
                cut = reply.finish_reason == "length"
                problems = [
                    "the reply was cut off before the JSON object was complete; reply again with a shorter JSON object"
                    if cut
                    else "the reply was not a single valid JSON object"
                ]
            else:
                candidate, problems = self._validate(model_cls, parsed)
                if not problems and candidate is not None and check is not None:
                    problems = [str(p) for p in check(candidate)]
                    if problems and attempt == 1:
                        problems = []  # the caller's validators drop what is still wrong; no third call
            if not problems and candidate is not None:
                data, outcome, error = candidate, "ok" if attempt == 0 else "ok_after_retry", None
                break
            if candidate is not None and attempt == 0:
                first_good = candidate
            if attempt == 1:
                if first_good is not None:  # the first reply was usable; only the retry went wrong
                    data, outcome, error = first_good, "ok", None
                else:
                    data, outcome = None, "invalid"
                    error = "invalid reply: " + "; ".join(problems)[:300]
                break
            attempt_messages = [
                *messages,
                {
                    "role": "user",
                    "content": "Your previous reply could not be used. Problems:\n"
                    + "\n".join(f"- {p}" for p in problems)
                    + "\nReply again with only the corrected JSON object.",
                },
            ]

        latency_ms = int((time.perf_counter() - started) * 1000)
        error = self._scrub(error) if error else None
        log.debug("llm call task=%s outcome=%s latency_ms=%d", task, outcome, latency_ms)
        if self._recorder is not None:
            try:
                self._recorder(
                    CallRecord(task, self.model, reasoning, prompt_total, completion_total, latency_ms, outcome, error)
                )
            except Exception as exc:
                log.warning("could not record llm call: %s", type(exc).__name__)
        return LLMResult(data=data, raw=raw, usage=Usage(prompt_total, completion_total), outcome=outcome)

    @staticmethod
    def _validate(model_cls: type[BaseModel] | None, parsed: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        if model_cls is None:
            return parsed, []
        try:
            model = model_cls.model_validate(parsed)
        except ValidationError as exc:
            return None, _format_errors(exc)
        return model.model_dump(mode="json", exclude_none=True), []

    def _pace(self) -> None:
        if self._last_end is not None and self.gap_s > 0:
            wait = self.gap_s - (self._monotonic() - self._last_end)
            if wait > 0:
                self._sleep(wait)

    def _body(
        self, task: str, messages: list[dict[str, str]], schema: dict[str, Any], max_tokens: int, reasoning: str
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0}
        if reasoning and reasoning not in self._bad_reasoning:
            body["reasoning_effort"] = reasoning
        if self._mode == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": task, "strict": True, "schema": schema},
            }
        elif self._mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        else:
            hint = "Reply with one JSON object that follows this JSON Schema:\n" + json.dumps(
                schema, separators=(",", ":")
            )
            patched = [dict(m) for m in messages]
            for m in patched:
                if m["role"] == "system":
                    m["content"] = m["content"] + "\n\n" + hint
                    break
            else:
                patched.insert(0, {"role": "system", "content": hint})
            body["messages"] = patched
        return body

    def _exchange(
        self, task: str, messages: list[dict[str, str]], schema: dict[str, Any], max_tokens: int, reasoning: str
    ) -> _Reply:
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        backoffs = list(self.backoff_s)
        for _ in range(12):
            body = self._body(task, messages, schema, max_tokens, reasoning)
            if self._log_bodies:
                log.debug("llm request task=%s body=%s", task, self._scrub(json.dumps(body, ensure_ascii=False)))
            self._pace()
            try:
                response = self._http.post(f"{self._root}/chat/completions", json=body, headers=headers)
            except httpx.TimeoutException as exc:
                self._last_end = self._monotonic()
                return _Reply(None, outcome="timeout", error=f"timeout: {type(exc).__name__}")
            except httpx.HTTPError as exc:
                self._last_end = self._monotonic()
                return _Reply(None, outcome="http_error", error=f"{type(exc).__name__}: {self._scrub(str(exc))}"[:300])
            self._last_end = self._monotonic()
            status = response.status_code
            if status == 429 or status >= 500:
                if backoffs:
                    self._sleep(backoffs.pop(0))
                    continue
                return _Reply(status, outcome="http_error", error=f"HTTP {status}")
            if status in (400, 422):
                hint = response.text[:500]
                if "reasoning_effort" in body and _REASONING_HINT.search(hint):
                    self._bad_reasoning.add(reasoning)
                    continue
                if "response_format" in body and self._mode in _NEXT_MODE and _FORMAT_HINT.search(hint):
                    self._mode = _NEXT_MODE[self._mode]
                    continue
            if status >= 400:
                return _Reply(status, outcome="http_error", error=f"HTTP {status}")
            return self._read(response)
        return _Reply(None, outcome="http_error", error="too many fallbacks")

    @staticmethod
    def _read(response: httpx.Response) -> _Reply:
        try:
            payload = response.json()
            choice = payload["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            return _Reply(response.status_code, outcome="http_error", error="malformed response body")
        if isinstance(content, list):
            content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        if not isinstance(content, str):
            return _Reply(response.status_code, outcome="http_error", error="malformed response body")
        usage_raw = payload.get("usage") if isinstance(payload, dict) else None
        usage = Usage()
        if isinstance(usage_raw, dict):
            p, c = usage_raw.get("prompt_tokens"), usage_raw.get("completion_tokens")
            usage = Usage(p if isinstance(p, int) else None, c if isinstance(c, int) else None)
        reason = choice.get("finish_reason")
        return _Reply(
            response.status_code,
            content=content,
            finish_reason=reason if isinstance(reason, str) else None,
            usage=usage,
        )
