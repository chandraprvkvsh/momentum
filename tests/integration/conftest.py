"""Fixtures for the services integration tests: tmp SQLite, FakeClock, the real LLM client against the fake server."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from svc_helpers import T0, TZ, Env

from fake_llm.server import FakeLLMController, start_fake_llm
from momentum.clock import FakeClock
from momentum.db import connection, migrate
from momentum.llm.client import LLMClient, db_recorder


@pytest.fixture(scope="module")
def svc_server() -> Iterator[FakeLLMController]:
    server = start_fake_llm()
    try:
        yield server.controller
    finally:
        server.stop()


@pytest.fixture
def env(svc_server: FakeLLMController, tmp_path: Path) -> Iterator[Env]:
    svc_server.reset()
    svc_server.set_mode(
        "json_schema",
        supports_json_schema=True,
        supports_json_object=True,
        report_usage=True,
        delay_s=0.0,
        accepted_reasoning=["none", "low", "medium", "high"],
    )
    db = connection.connect(tmp_path / "app.db")
    migrate.migrate(db, backups_dir=tmp_path / "backups", now=T0)
    client = LLMClient(
        base_url=svc_server.base_url,
        api_key=None,
        model="fake-model",
        recorder=db_recorder(db),
        sleep=lambda _s: None,
        gap_s=0.0,
    )
    try:
        yield Env(db=db, clock=FakeClock(T0), llm=client, ctl=svc_server, path=tmp_path, tz=TZ)
    finally:
        client.close()
        db.close()
