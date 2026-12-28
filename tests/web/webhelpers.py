"""Helpers for the web tests: a synchronous httpx ASGI client, scripted LLM replies and user-authored rows."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI

from fake_llm.server import FakeLLMController
from momentum.clock import FakeClock
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.timeutil.zones import utc_to_local

T0 = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)  # a Friday; Europe/London is UTC+0 in November
TZ = "Europe/London"
PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
ORIGIN = BASE
FAKE_KEY = "test-only-endpoint-key-0123456789"  # secret-scan: allow
COOKIE = "momentum_csrf"
BANNED = ("overdue", "failed", "behind", "lazy", "should have", "streak", "you missed", "failure", "failing", "score")
PAGES = (
    "/",
    "/capture",
    "/plan",
    "/plan/morning",
    "/goals",
    "/reminders",
    "/review",
    "/context",
    "/settings",
    "/doctor",
)


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


class Web:
    """Synchronous wrapper over httpx.AsyncClient + ASGITransport (one event loop, one cookie jar)."""

    def __init__(self, app: FastAPI, base: str = BASE) -> None:
        self.loop = asyncio.new_event_loop()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base)

    def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return self.loop.run_until_complete(self.client.request(method, path, **kw))

    def get(self, path: str, **kw: Any) -> httpx.Response:
        return self.request("GET", path, **kw)

    @property
    def token(self) -> str:
        if COOKIE not in self.client.cookies:
            self.get("/capture")
        return str(self.client.cookies[COOKIE])

    def post(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        *,
        csrf: bool | str = True,
        origin: str | None = ORIGIN,
        headers: dict[str, str] | None = None,
        **kw: Any,
    ) -> httpx.Response:
        body = dict(data or {})
        if csrf is True:
            body["csrf_token"] = self.token
        elif isinstance(csrf, str):
            self.token  # noqa: B018 - make sure a cookie exists
            body["csrf_token"] = csrf
        hdrs = dict(headers or {})
        if origin is not None:
            hdrs["Origin"] = origin
        return self.request("POST", path, data=body, headers=hdrs, **kw)

    def follow(self, resp: httpx.Response) -> httpx.Response:
        assert resp.status_code in (302, 303), (resp.status_code, resp.text[:300])
        return self.get(resp.headers["location"])

    def post_follow(self, path: str, data: dict[str, Any] | None = None, **kw: Any) -> httpx.Response:
        resp = self.post(path, data, **kw)
        return self.follow(resp) if resp.status_code in (302, 303) else resp

    def close(self) -> None:
        self.loop.run_until_complete(self.client.aclose())
        self.loop.close()


def is_backstop(body: dict[str, Any]) -> bool:
    return "crisis classifier" in json.dumps(body["messages"][0]["content"]).lower()


@dataclass
class Site:
    web: Web
    app: FastAPI
    db: sqlite3.Connection
    clock: FakeClock
    ctl: FakeLLMController
    path: Path
    tz: str = TZ
    seen: list[int] = field(default_factory=list)

    @property
    def now(self) -> datetime:
        return self.clock.now_utc()

    def reply(self, *contents: str | dict[str, Any], sticky: bool = False) -> None:
        items: list[dict[str, Any]] = []
        for c in contents:
            if isinstance(c, dict) and ("status" in c or "content" in c):
                items.append(c)
            elif isinstance(c, dict):
                items.append({"content": json.dumps(c)})
            else:
                items.append({"content": c})
        self.ctl.script(items, sticky=sticky)

    def count(self, table: str) -> int:
        return int(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608

    def all_chat_requests(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.ctl.requests() if r["path"] == "/v1/chat/completions"]

    def backstop_requests(self) -> list[dict[str, Any]]:
        """Crisis-backstop calls (ADDENDUM-4): one per capture or voice transcript the code detector let through."""
        return [b for b in self.all_chat_requests() if is_backstop(b)]

    def chat_requests(self) -> list[dict[str, Any]]:
        """Task calls only; the crisis backstop has its own list."""
        return [b for b in self.all_chat_requests() if not is_backstop(b)]

    def proposals(self, **where: Any) -> list[sqlite3.Row]:
        return repo.list_rows(self.db, "proposals", where=where)


def item(kind: str = "task", title: str = "Ring the vet", quote: str = "ring the vet", **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "title": title, "source_quote": quote, "confidence": 0.9, **extra}


def parse_reply(
    items: list[dict[str, Any]] | None = None, questions: list[dict[str, Any]] | None = None, **top: Any
) -> dict[str, Any]:
    return {"items": items or [], "questions": questions or [], **top}


def add_task(db: sqlite3.Connection, title: str, now: datetime = T0, **fields: Any) -> int:
    values: dict[str, Any] = {"title": title, "next_action": title, "estimate_min": 30}
    values.update(fields)
    with write_tx(db):
        return repo.insert_task(db, epoch(now), **values)


def add_block(
    db: sqlite3.Connection,
    task_id: int | None,
    start: datetime,
    end: datetime,
    *,
    title: str = "block",
    status: str = "committed",
    kind: str = "task",
    tz: str = TZ,
) -> int:
    with write_tx(db):
        return repo.insert_time_block(
            db,
            epoch(start),
            task_id=task_id,
            title=title,
            start_local=utc_to_local(start, tz).strftime("%Y-%m-%dT%H:%M"),
            end_local=utc_to_local(end, tz).strftime("%Y-%m-%dT%H:%M"),
            tz=tz,
            start_utc=epoch(start),
            end_utc=epoch(end),
            kind=kind,
            pinned=0,
            status=status,
        )


def add_reminder(db: sqlite3.Connection, title: str, due: datetime, tz: str = TZ) -> tuple[int, int]:
    """A one-off explicit reminder with one pending instance. Returns (reminder_id, instance_id)."""
    local = utc_to_local(due, tz).strftime("%Y-%m-%dT%H:%M")
    with write_tx(db):
        rid = repo.insert_reminder(db, epoch(T0), title=title, fire_local=local, tz=tz, **{"class": "explicit"})
        iid = repo.insert_instance_once(
            db, reminder_id=rid, occurrence_key=local[:10], due_local=local, tz=tz, due_utc=epoch(due), status="pending"
        )
    assert iid is not None
    return rid, iid


def seed_availability(site: Site, start: str = "08:00", end: str = "20:00") -> None:
    from momentum.services import context

    context.set_availability(
        site.db, [{"weekday": d, "start": start, "end": end, "kind": "work"} for d in range(7)], now=site.now
    )


def text_of(html: str) -> str:
    """Visible-ish text of a page: tags dropped, entities left as they are."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


Check = Callable[[str], bool]
