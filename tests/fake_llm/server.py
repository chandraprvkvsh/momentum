"""A fake OpenAI-compatible LLM server for tests. Loopback only, no network, no real model.

Endpoints: POST /v1/chat/completions, GET /v1/models, plus test controls:
GET /_requests, POST /_reset, POST /_control.

Fixture choice: a `fixture_id: <id>` marker in the system message selects
fixtures/<id>.json; otherwise fixtures/<sha256 of the last user message>.json. The fixture
JSON becomes the assistant message content. Modes: json_schema (normal), invalid_once,
invalid_always, http_500, slow, http_429. The initial mode comes from FAKE_LLM_MODE.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

FIXTURES_DIR = Path(__file__).parent / "fixtures"
MODES = ("json_schema", "invalid_once", "invalid_always", "http_500", "slow", "http_429")
INVALID_CONTENT = "{not valid json"
_MARKER = re.compile(r"fixture_id:\s*([A-Za-z0-9_.-]+)")


@dataclass
class _State:
    mode: str = "json_schema"
    delay_s: float = 0.5
    supports_json_schema: bool = True
    supports_json_object: bool = True
    script: list[dict[str, Any]] = field(default_factory=list)
    script_sticky: bool = False
    backstop_script: list[dict[str, Any]] = field(default_factory=list)
    report_usage: bool = True
    accepted_reasoning: list[str] = field(default_factory=lambda: ["none", "low", "medium", "high"])
    requests: list[dict[str, Any]] = field(default_factory=list)
    invalid_seen: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def _tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _error(status: int, message: str, **headers: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": "fake_llm_error"}}, status_code=status, headers=headers)


def create_app(fixtures_dir: Path | None = None) -> FastAPI:
    fixtures = fixtures_dir or FIXTURES_DIR
    state = _State(mode=os.environ.get("FAKE_LLM_MODE", "json_schema"))
    app = FastAPI(title="fake-llm")
    app.state.fake = state

    def record(request: Request, body: Any) -> None:
        with state.lock:
            state.requests.append(
                {
                    "method": request.method,
                    "path": request.url.path,
                    "body": body,
                    "authorization_present": "authorization" in request.headers,
                }
            )

    @app.get("/v1/models")
    async def models(request: Request) -> JSONResponse:
        record(request, None)
        return JSONResponse({"object": "list", "data": [{"id": "fake-model", "object": "model", "owned_by": "fake"}]})

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> JSONResponse:
        body = await request.json()
        record(request, body)
        messages = body.get("messages") or []
        system = "\n".join(_text_of(m.get("content")) for m in messages if m.get("role") == "system")
        last_user = next((_text_of(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), "")

        mode = state.mode
        if mode == "http_500":
            return _error(500, "fake server error")
        if mode == "http_429":
            return _error(429, "fake rate limit", **{"Retry-After": "1"})
        if mode == "slow":
            await asyncio.sleep(state.delay_s)

        effort = body.get("reasoning_effort")
        if effort is not None and effort not in state.accepted_reasoning:
            return _error(400, f"unsupported reasoning_effort: {effort!r}")
        fmt = body.get("response_format") or {}
        if fmt.get("type") == "json_schema" and not state.supports_json_schema:
            return _error(400, "response_format json_schema is not supported")
        if fmt.get("type") == "json_object" and not state.supports_json_object:
            return _error(400, "response_format json_object is not supported")

        scripted: dict[str, Any] | None = None
        with state.lock:
            if "crisis classifier" in system.lower():
                # The crisis backstop has its own queue so it never consumes a reply scripted for a task.
                scripted = state.backstop_script.pop(0) if state.backstop_script else {"content": '{"crisis": false}'}
            elif state.script:
                scripted = state.script[0] if state.script_sticky and len(state.script) == 1 else state.script.pop(0)
        if scripted is not None:
            if "status" in scripted:
                return _error(int(scripted["status"]), "scripted error")
            content = str(scripted.get("content", ""))
            scripted_payload: dict[str, Any] = {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model") or "fake-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": scripted.get("finish_reason", "stop"),
                    }
                ],
            }
            if state.report_usage:
                prompt = _tokens("".join(_text_of(m.get("content")) for m in messages))
                scripted_payload["usage"] = {
                    "prompt_tokens": prompt,
                    "completion_tokens": _tokens(content),
                    "total_tokens": prompt + _tokens(content),
                }
            return JSONResponse(scripted_payload)

        marker = _MARKER.search(system)
        key = marker.group(1) if marker else hashlib.sha256(last_user.encode("utf-8")).hexdigest()
        path = fixtures / f"{key}.json"
        if not path.is_file():
            return _error(404, f"no fixture for key {key}")

        if mode == "invalid_always":
            content = INVALID_CONTENT
        elif mode == "invalid_once" and key not in state.invalid_seen:
            with state.lock:
                state.invalid_seen.add(key)
            content = INVALID_CONTENT
        else:
            content = json.dumps(json.loads(path.read_text(encoding="utf-8")))

        payload: dict[str, Any] = {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model") or "fake-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        }
        if state.report_usage:
            prompt = _tokens("".join(_text_of(m.get("content")) for m in messages))
            completion = _tokens(content)
            payload["usage"] = {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            }
        return JSONResponse(payload)

    @app.get("/_requests")
    async def requests_list() -> JSONResponse:
        with state.lock:
            return JSONResponse(list(state.requests))

    @app.post("/_reset")
    async def reset() -> JSONResponse:
        with state.lock:
            state.requests.clear()
            state.invalid_seen.clear()
            state.script.clear()
            state.backstop_script.clear()
            state.script_sticky = False
        return JSONResponse({"ok": True})

    @app.post("/_script_backstop")
    async def set_backstop_script(request: Request) -> JSONResponse:
        """Queue replies for the crisis backstop only (default reply: {"crisis": false})."""
        data = await request.json()
        with state.lock:
            state.backstop_script = list(data.get("replies", []))
        return JSONResponse({"ok": True, "queued": len(state.backstop_script)})

    @app.post("/_script")
    async def set_script(request: Request) -> JSONResponse:
        """Queue scripted replies.

        Body: {"replies": [{"content": str, "finish_reason"?: str} | {"status": int}], "sticky": bool}.

        Replies are served in order, ahead of fixtures. With sticky=true the last reply repeats forever.
        """
        data = await request.json()
        with state.lock:
            state.script = list(data.get("replies", []))
            state.script_sticky = bool(data.get("sticky", False))
        return JSONResponse({"ok": True, "queued": len(state.script)})

    @app.post("/_control")
    async def control(request: Request) -> JSONResponse:
        data = await request.json()
        mode = data.get("mode", state.mode)
        if mode not in MODES:
            return _error(400, f"unknown mode {mode!r}")
        with state.lock:
            state.mode = mode
            state.invalid_seen.clear()
            for name in (
                "delay_s",
                "supports_json_schema",
                "supports_json_object",
                "report_usage",
                "accepted_reasoning",
            ):
                if name in data:
                    setattr(state, name, data[name])
        return JSONResponse({"ok": True, "mode": state.mode})

    return app


class FakeLLMController:
    """Test-side handle: switch modes and read back recorded requests."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def _post(self, path: str, payload: dict[str, Any] | None = None) -> None:
        httpx.post(f"{self.base_url}{path}", json=payload or {}, timeout=10).raise_for_status()

    def set_mode(self, mode: str, **settings: Any) -> None:
        self._post("/_control", {"mode": mode, **settings})

    def configure(self, **settings: Any) -> None:
        """Change capability switches (supports_json_schema, report_usage, accepted_reasoning, delay_s)."""
        self._post("/_control", settings)

    def script(self, replies: list[dict[str, Any]], *, sticky: bool = False) -> None:
        """Queue raw replies (content/finish_reason or status) served before any fixture."""
        self._post("/_script", {"replies": replies, "sticky": sticky})

    def script_backstop(self, replies: list[dict[str, Any]]) -> None:
        """Queue replies for the crisis backstop (served before the default {"crisis": false})."""
        self._post("/_script_backstop", {"replies": replies})

    def requests(self) -> list[dict[str, Any]]:
        response = httpx.get(f"{self.base_url}/_requests", timeout=10)
        response.raise_for_status()
        data: list[dict[str, Any]] = response.json()
        return data

    def reset(self) -> None:
        self._post("/_reset")


@dataclass
class RunningServer:
    server: uvicorn.Server
    thread: threading.Thread
    controller: FakeLLMController

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def start_fake_llm(fixtures_dir: Path | None = None) -> RunningServer:
    """Start the fake server on an ephemeral 127.0.0.1 port in a background thread."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    config = uvicorn.Config(create_app(fixtures_dir), log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("fake LLM server did not start")
        time.sleep(0.01)
    return RunningServer(server, thread, FakeLLMController(f"http://127.0.0.1:{port}"))
