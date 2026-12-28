from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from llm_helpers import ALL_REASONING, FAKE_KEY, Rig

from fake_llm.server import FakeLLMController, start_fake_llm
from momentum.db import connection, migrate
from momentum.llm.client import LLMClient


@pytest.fixture(scope="module")
def llm_server() -> Iterator[FakeLLMController]:
    server = start_fake_llm()
    try:
        yield server.controller
    finally:
        server.stop()


@pytest.fixture
def ctl(llm_server: FakeLLMController) -> FakeLLMController:
    llm_server.reset()
    llm_server.set_mode(
        "json_schema",
        supports_json_schema=True,
        supports_json_object=True,
        report_usage=True,
        delay_s=0.5,
        accepted_reasoning=ALL_REASONING,
    )
    return llm_server


@pytest.fixture
def make_rig(ctl: FakeLLMController) -> Callable[..., Rig]:
    def factory(**overrides: Any) -> Rig:
        sleeps: list[float] = []
        kwargs: dict[str, Any] = {
            "base_url": ctl.base_url,
            "api_key": FAKE_KEY,
            "model": "fake-model",
            "sleep": sleeps.append,
            "gap_s": 0.0,
        }
        kwargs.update(overrides)
        return Rig(client=LLMClient(**kwargs), ctl=ctl, sleeps=sleeps)

    return factory


@pytest.fixture
def rig(make_rig: Callable[..., Rig]) -> Rig:
    return make_rig()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Any]:
    conn = connection.connect(tmp_path / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "backups")
    try:
        yield conn
    finally:
        conn.close()
