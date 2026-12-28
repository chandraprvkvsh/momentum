"""Local web security (PLAN section 2.6): Host allowlist, Origin check, double-submit CSRF, response headers.

There is no CORS support on purpose: nothing here ever sends an `Access-Control-*` header.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from fastapi import HTTPException, Request
from starlette.datastructures import Headers, MutableHeaders

__all__ = ["COOKIE", "CSP", "SecurityMiddleware", "allowed_hosts", "allowed_origins", "csrf_guard", "csrf_token"]

COOKIE = "momentum_csrf"
FORM_FIELD = "csrf_token"
HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD"})
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def allowed_origins(port: int) -> frozenset[str]:
    return frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})


def new_token() -> str:
    return secrets.token_urlsafe(32)


def csrf_token(request: Request) -> str:
    """The session's CSRF token: the cookie when the browser has one, otherwise a new one (set on the response)."""
    existing = request.cookies.get(COOKIE)
    if existing:
        return existing
    state = request.scope.setdefault("state", {})
    if "csrf_new" not in state:
        state["csrf_new"] = new_token()
    return str(state["csrf_new"])


async def csrf_guard(request: Request) -> None:
    """Double submit: the form field (or `X-CSRF-Token` header) must equal the SameSite=Strict cookie."""
    if request.method in SAFE_METHODS:
        return
    cookie = request.cookies.get(COOKIE)
    sent = request.headers.get(HEADER)
    if not sent:
        form = await request.form()
        value = form.get(FORM_FIELD)
        sent = value if isinstance(value, str) else None
    if not cookie or not sent or not hmac.compare_digest(cookie.encode(), sent.encode()):
        raise HTTPException(status_code=403, detail="Missing or wrong CSRF token.")


def _security_headers(headers: MutableHeaders, path: str) -> None:
    headers["Content-Security-Policy"] = CSP
    headers["X-Frame-Options"] = "DENY"
    headers["X-Content-Type-Options"] = "nosniff"
    headers["Referrer-Policy"] = "same-origin"  # "no-referrer" would null the Origin we check
    headers["Cross-Origin-Resource-Policy"] = "same-origin"
    headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if "cache-control" not in headers:
        headers["Cache-Control"] = "no-cache" if path.startswith("/static/") else "no-store"


class SecurityMiddleware:
    """Pure ASGI middleware: refuses a bad Host or Origin before routing, then adds headers and the CSRF cookie."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]], port: int) -> None:
        self.app = app
        self.hosts = allowed_hosts(port)
        self.origins = allowed_origins(port)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        path = str(scope.get("path", "/"))
        host = headers.get("host", "").strip().lower()
        if host not in self.hosts:
            await self._deny(scope, send, 400, "Bad Host header.")
            return
        if scope["method"] not in SAFE_METHODS and headers.get("origin", "") not in self.origins:
            await self._deny(scope, send, 403, "Bad Origin header.")
            return

        async def send_wrapped(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                _security_headers(out, path)
                new = scope.get("state", {}).get("csrf_new")
                if new:
                    out.append("Set-Cookie", f"{COOKIE}={new}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
            await send(message)

        await self.app(scope, receive, send_wrapped)

    async def _deny(self, scope: Scope, send: Send, status: int, text: str) -> None:
        body = text.encode()
        out = MutableHeaders(raw=[(b"content-type", b"text/plain; charset=utf-8")])
        _security_headers(out, str(scope.get("path", "/")))
        out["Content-Length"] = str(len(body))
        await send({"type": "http.response.start", "status": status, "headers": out.raw})
        await send({"type": "http.response.body", "body": body})
