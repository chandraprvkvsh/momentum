# adapted from momentum/web/bodycap.py; superset of the focus-shield and business-hub variants
"""A request body cap for chosen paths, applied before the body is parsed (an upload is never read past its cap).

The Content-Length header is checked first; a body sent without one (chunked) is counted as it arrives and cut off
at the cap. Either way the answer is a plain 413 and the route never runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from typing import Any

from starlette.datastructures import Headers

__all__ = ["BodyCap"]

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class _TooLarge(Exception):
    pass


class BodyCap:
    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        rules: Mapping[str, int],
        default: int | None = None,
        overrides: Mapping[str, int] | None = None,
        say_limit: bool = False,
    ) -> None:
        self.app = app
        self.say_limit = say_limit
        self.rules = dict(rules)
        self.default = default
        self.rules.update(overrides or {})

    def _cap(self, path: str) -> int | None:
        if path in self.rules:
            return self.rules[path]
        for rule, size in self.rules.items():  # "/prefix/*" covers everything under the prefix
            if rule != "*" and rule.endswith("/*") and path.startswith(rule[:-1]):
                return size
        return self.rules.get("*", self.default)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        cap = self._cap(str(scope.get("path", ""))) if scope["type"] == "http" else None
        if cap is None or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        length = Headers(scope=scope).get("content-length")
        if length is not None and (not length.isdigit() or int(length) > cap):
            await self._refuse(send, cap)
            return
        total = 0
        started = False
        exceeded = False

        async def counting_receive() -> Message:
            nonlocal total, exceeded
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > cap:
                    exceeded = True
                    raise _TooLarge
            return message

        async def tracking_send(message: Message) -> None:
            # the framework may turn the aborted read into its own error page; whatever it sends becomes the 413
            nonlocal started
            if exceeded:
                if message["type"] == "http.response.start" and not started:
                    started = True
                    await self._refuse(send, cap)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _TooLarge:
            if not started:
                await self._refuse(send, cap)

    async def _refuse(self, send: Send, cap: int | None = None) -> None:
        body = b"That upload is too large."
        if self.say_limit and cap is not None:
            if cap >= 1024 * 1024 and cap % (1024 * 1024) == 0:
                size = f"{cap // (1024 * 1024)} MiB"
            elif cap >= 1024:
                size = f"{cap // 1024} KiB"
            else:
                size = f"{cap} bytes"
            body = f"That request is too large (the limit here is {size}). Send less and try again.".encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
