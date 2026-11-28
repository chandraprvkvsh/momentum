"""Recording wrapper around any LLM, plus the live-run guards (call and token caps, pacing, lock).

The wrapper keeps what a human needs to read a transcript: the message structure of each prompt (nonce redacted),
the raw reply and the outcome. It never keeps credentials: callers pass the secret strings to redact.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

NONCE = re.compile(r"nonce=[A-Za-z0-9_-]+")
LOCK_NAME = "local-llm-live.lock"


class CapReached(RuntimeError):
    """A live-run cap (HTTP calls or total tokens) was reached; the run must stop."""


def redact_nonce(text: str) -> str:
    return NONCE.sub("nonce=<redacted>", text)


def scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


@dataclass
class CallLog:
    index: int
    task: str
    reasoning: str
    max_tokens: int
    messages: list[dict[str, str]]
    raw: str
    outcome: str
    prompt_tokens: int | None
    completion_tokens: int | None
    leaked: bool = False
    """True when a secret value appeared in the raw prompt (checked before the transcript is scrubbed)."""
    seconds: float | None = None
    """Seconds spent waiting on the endpoint (retries included; pacing and backoff sleeps are taken out)."""


@dataclass
class Meter:
    """Counts HTTP requests and tokens. `max_calls`/`max_tokens` of None mean unlimited (fake mode)."""

    max_calls: int | None = None
    max_tokens: int | None = None
    http_calls: int = 0
    tokens: int = 0
    exhausted: bool = False
    slept: float = 0.0
    """Seconds the client spent in its own pacing and backoff sleeps (not endpoint time)."""

    def sleep(self, seconds: float) -> None:
        self.slept += seconds
        time.sleep(seconds)

    def before_request(self) -> None:
        if self.max_calls is not None and self.http_calls >= self.max_calls:
            self.exhausted = True
            raise CapReached(f"call cap of {self.max_calls} reached")
        if self.max_tokens is not None and self.tokens >= self.max_tokens:
            self.exhausted = True
            raise CapReached(f"token cap of {self.max_tokens} reached")
        self.http_calls += 1


class CountingTransport(httpx.BaseTransport):
    """Wraps a real transport; refuses to send once a cap is reached."""

    def __init__(self, inner: httpx.BaseTransport, meter: Meter) -> None:
        self._inner = inner
        self._meter = meter

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._meter.before_request()
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


@dataclass
class RecordingLLM:
    """Implements the LLM protocol by delegating to `inner` and logging every call."""

    inner: Any
    meter: Meter
    secrets: list[str] = field(default_factory=list)
    calls: list[CallLog] = field(default_factory=list)

    def complete_json(
        self, task: str, messages: Sequence[Any], schema: dict[str, Any], max_tokens: int, reasoning: str, **kw: Any
    ) -> Any:
        started, slept_before = time.monotonic(), self.meter.slept
        result = self.inner.complete_json(task, messages, schema, max_tokens, reasoning, **kw)
        elapsed = max(0.0, time.monotonic() - started - (self.meter.slept - slept_before))
        used = (result.usage.prompt_tokens or 0) + (result.usage.completion_tokens or 0)
        self.meter.tokens += used
        leaked = any(sec and sec in m["content"] for m in messages for sec in self.secrets)
        shown = [{"role": m["role"], "content": scrub(redact_nonce(m["content"]), self.secrets)} for m in messages]
        self.calls.append(
            CallLog(
                index=len(self.calls) + 1,
                task=task,
                reasoning=reasoning,
                max_tokens=max_tokens,
                messages=shown,
                raw=scrub(result.raw, self.secrets),
                outcome=str(result.outcome),
                prompt_tokens=result.usage.prompt_tokens,
                completion_tokens=result.usage.completion_tokens,
                leaked=leaked,
                seconds=round(elapsed, 3),
            )
        )
        return result

    def take_calls(self) -> list[CallLog]:
        out, self.calls = self.calls, []
        return out


def prompt_fingerprint(messages: Sequence[dict[str, str]]) -> str:
    joined = "\n".join(m["role"] + ":" + redact_nonce(m["content"]) for m in messages)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


@contextlib.contextmanager
def live_lock() -> Iterator[None]:
    """Hold the shared live-endpoint lock (the same file `flock "$XDG_RUNTIME_DIR/local-llm-live.lock"` uses)."""
    if os.environ.get("EVALS_LOCK_HELD") == "1":  # the caller already holds the lock (for example via flock(1))
        yield
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"  # noqa: S108 - same fallback the shell lock uses
    path = Path(runtime) / LOCK_NAME
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
