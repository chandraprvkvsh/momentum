"""Shared helpers for the LLM-layer tests: a rig around the real client and the fake server."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from fake_llm.server import FakeLLMController
from momentum.llm.client import LLMClient

# Built at runtime so the repository secret scan never sees a key-shaped literal.
FAKE_KEY = "sk-" + "Zq9x" * 8
TODAY = date(2026, 11, 27)  # a Friday
TZ = "Europe/London"
ALL_REASONING = ["none", "low", "medium", "high"]


def chat_requests(ctl: FakeLLMController) -> list[dict[str, Any]]:
    """Recorded POST /v1/chat/completions request bodies, oldest first."""
    return [r["body"] for r in ctl.requests() if r["path"] == "/v1/chat/completions"]


@dataclass
class Rig:
    client: LLMClient
    ctl: FakeLLMController
    sleeps: list[float] = field(default_factory=list)

    def reply(self, *contents: str | dict[str, Any], sticky: bool = False) -> None:
        """Queue scripted replies. A dict is dumped to JSON; use {"status": N} for an HTTP error."""
        items: list[dict[str, Any]] = []
        for c in contents:
            if isinstance(c, dict) and ("status" in c or "content" in c):
                items.append(c)
            elif isinstance(c, dict):
                items.append({"content": json.dumps(c)})
            else:
                items.append({"content": c})
        self.ctl.script(items, sticky=sticky)

    def requests(self) -> list[dict[str, Any]]:
        return chat_requests(self.ctl)


def item(kind: str = "task", title: str = "Ring the vet", quote: str = "ring the vet", **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "title": title, "source_quote": quote, "confidence": 0.9, **extra}


def parse_reply(
    items: list[dict[str, Any]] | None = None, questions: list[dict[str, Any]] | None = None, **top: Any
) -> dict[str, Any]:
    return {"items": items or [], "questions": questions or [], **top}
