"""Voice test fixtures: the real web app on a tmp database with a fake LLM server and a fake transcriber."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "web"))  # reuse the web tests' helpers

from webhelpers import FAKE_KEY, PORT, T0, TZ, Site, Web

from fake_llm.server import FakeLLMController, start_fake_llm
from momentum.clock import FakeClock
from momentum.db import connection, migrate
from momentum.llm.client import LLMClient, db_recorder
from momentum.web.app import create_app


@pytest.fixture(scope="module")
def voice_llm_server() -> Iterator[FakeLLMController]:
    server = start_fake_llm()
    try:
        yield server.controller
    finally:
        server.stop()


@pytest.fixture
def site(voice_llm_server: FakeLLMController, tmp_path: Path) -> Iterator[Site]:
    voice_llm_server.reset()
    voice_llm_server.set_mode(
        "json_schema",
        supports_json_schema=True,
        supports_json_object=True,
        report_usage=True,
        delay_s=0.0,
        accepted_reasoning=["none", "low", "medium", "high"],
    )
    db_file = tmp_path / "xdg-data" / "momentum" / "app.db"
    db = connection.connect(db_file)
    migrate.migrate(db, backups_dir=tmp_path / "backups", now=T0)
    clock = FakeClock(T0)
    client = LLMClient(
        base_url=voice_llm_server.base_url,
        api_key=FAKE_KEY,
        model="fake-model",
        recorder=db_recorder(lambda: connection.connect(db_file)),
        sleep=lambda _s: None,
        gap_s=0.0,
    )
    app = create_app(
        db_path=db_file,
        clock=clock,
        llm=client,
        port=PORT,
        default_tz=TZ,
        dnd_probe=lambda: False,
        backups_dir=tmp_path / "backups",
    )
    web = Web(app)
    try:
        yield Site(web=web, app=app, db=db, clock=clock, ctl=voice_llm_server, path=tmp_path)
    finally:
        web.close()
        client.close()
        db.close()
