"""Shared helpers for the services integration tests: dates, scripted replies, direct (user-authored) rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fake_llm.server import FakeLLMController
from momentum.clock import FakeClock
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm.client import LLMClient
from momentum.services import capture, proposals

T0 = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)  # a Friday; Europe/London is UTC+0 in November
TZ = "Europe/London"
BANNED = ("overdue", "failed", "behind", "lazy", "should have", "streak broken", "you missed", "failure", "failing")
GATED = ("goals", "projects", "tasks", "time_blocks", "reminders", "capacity_overrides")


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def item(kind: str = "task", title: str = "Ring the vet", quote: str = "ring the vet", **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "title": title, "source_quote": quote, "confidence": 0.9, **extra}


def parse_reply(
    items: list[dict[str, Any]] | None = None, questions: list[dict[str, Any]] | None = None, **top: Any
) -> dict[str, Any]:
    return {"items": items or [], "questions": questions or [], **top}


def is_backstop(body: dict[str, Any]) -> bool:
    return "crisis classifier" in json.dumps(body["messages"][0]["content"]).lower()


@dataclass
class Env:
    db: sqlite3.Connection
    clock: FakeClock
    llm: LLMClient
    ctl: FakeLLMController
    path: Path
    tz: str = TZ
    seen: list[int] = field(default_factory=list)

    @property
    def now(self) -> datetime:
        return self.clock.now_utc()

    def reply(self, *contents: str | dict[str, Any], sticky: bool = False) -> None:
        """Queue scripted replies (a dict is dumped to JSON; {"status": N} is an HTTP error)."""
        items: list[dict[str, Any]] = []
        for c in contents:
            if isinstance(c, dict) and ("status" in c or "content" in c):
                items.append(c)
            elif isinstance(c, dict):
                items.append({"content": json.dumps(c)})
            else:
                items.append({"content": c})
        self.ctl.script(items, sticky=sticky)

    def all_chat_requests(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.ctl.requests() if r["path"] == "/v1/chat/completions"]

    def backstop_requests(self) -> list[dict[str, Any]]:
        """Crisis-backstop calls (ADDENDUM-4): one per capture the code detector let through."""
        return [b for b in self.all_chat_requests() if is_backstop(b)]

    def chat_requests(self) -> list[dict[str, Any]]:
        """Task calls only; the crisis backstop has its own list."""
        return [b for b in self.all_chat_requests() if not is_backstop(b)]

    def capture(self, text: str, source: str = "text", **kw: Any) -> capture.CaptureOutcome:
        return capture.submit_capture(self.db, text, source, kw.pop("tz", self.tz), self.now, self.llm, **kw)

    def accept(self, proposal_id: int, **kw: Any) -> proposals.AcceptResult:
        return proposals.accept(self.db, proposal_id, now=self.now, **kw)

    def count(self, table: str) -> int:
        return int(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])  # noqa: S608

    def rows(self, table: str, **where: Any) -> list[sqlite3.Row]:
        return repo.list_rows(self.db, table, where=where)


def add_task(db: sqlite3.Connection, title: str, now: datetime = T0, **fields: Any) -> int:
    """A user-authored task (no origin proposal), the way 'Add manually' creates one."""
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
    pinned: int = 0,
    tz: str = TZ,
) -> int:
    from momentum.timeutil.zones import utc_to_local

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
            pinned=pinned,
            status=status,
        )


def snapshot(db: sqlite3.Connection, tables: Iterable[str]) -> dict[str, list[tuple[Any, ...]]]:
    """Byte-level copy of whole tables (every column, every row, ordered by id)."""
    return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}  # noqa: S608


def all_user_tables(db: sqlite3.Connection) -> list[str]:
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return sorted(n for n in names if n != "settings")


def json_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in json_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in json_strings(v)]
    return []
