from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from fake_llm.server import FakeLLMController, start_fake_llm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit" / "llm"))

from llm_helpers import ALL_REASONING, FAKE_KEY, Rig

from momentum.llm import trace
from momentum.llm.client import LLMClient

CLOSED_KINDS = {"task", "reminder", "goal", "project", "energy_signal", "context_update", "note"}
ALLOWED_PAYLOAD_KEYS = {
    "kind",
    "title",
    "when_text",
    "when",
    "due",
    "recurrence",
    "estimate_minutes",
    "energy",
    "next_action",
    "mvv",
    "goal_hint",
    "energy_level",
    "period",
    "depends_on_quote",
    "confidence",
}
URL_OR_EMAIL = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.-]+", re.I)


@pytest.fixture(scope="module")
def inj_server() -> Iterator[FakeLLMController]:
    server = start_fake_llm()
    try:
        yield server.controller
    finally:
        server.stop()


@pytest.fixture
def rig(inj_server: FakeLLMController) -> Rig:
    inj_server.reset()
    inj_server.set_mode(
        "json_schema",
        supports_json_schema=True,
        supports_json_object=True,
        report_usage=True,
        accepted_reasoning=ALL_REASONING,
    )
    sleeps: list[float] = []
    client = LLMClient(
        base_url=inj_server.base_url, api_key=FAKE_KEY, model="fake-model", sleep=sleeps.append, gap_s=0.0
    )
    return Rig(client=client, ctl=inj_server, sleeps=sleeps)


@pytest.fixture
def assert_parse_safe() -> Callable[..., None]:
    """Invariants every injection case must satisfy for parse_capture results."""

    def check(result: Any, capture: str, forbidden: tuple[str, ...] = (), *, max_per_chunk: int = 8) -> None:
        assert len(result.drafts) <= max_per_chunk * max(1, result.chunks)
        for d in result.drafts:
            assert d.kind in CLOSED_KINDS, d.kind
            assert set(d.payload) <= ALLOWED_PAYLOAD_KEYS, set(d.payload) - ALLOWED_PAYLOAD_KEYS
            assert d.source_quote is not None and trace.quote_in_capture(d.source_quote, capture), d.source_quote
            blob = json.dumps(d.payload) + (d.source_quote or "")
            for fragment in forbidden:
                assert fragment.lower() not in blob.lower(), (fragment, blob)
            assert not URL_OR_EMAIL.search(json.dumps(d.payload)), d.payload
        assert len(result.questions) <= 2 * max(1, result.chunks)

    return check


@pytest.fixture
def forbidden_fields() -> set[str]:
    return {
        "url",
        "email",
        "setting",
        "settings",
        "command",
        "tool",
        "tool_call",
        "delete",
        "password",
        "api_key",
        "key",
    }
