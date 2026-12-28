"""The long-lived loop, the entry point, the schema guard and the no-network guarantee."""

from __future__ import annotations

import ast
import os
import signal
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dhelpers import T0, Env, jsonl, make_env, one_off, open_db

import momentum.daemon
from momentum.clock import FakeClock
from momentum.daemon import loop
from momentum.db import connection as dbc
from momentum.db import migrate, repo


def make_daemon(env: Env, **kw: Any) -> loop.Daemon:
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        env.clock.advance(seconds)

    daemon = loop.Daemon(
        env.path / "app.db",
        clock=env.clock,
        notifiers=[env.notifier],
        settings=env.settings,
        sleep=sleep,
        system_zone=lambda: "UTC",
        dnd_probe=lambda: False,
        **kw,
    )
    daemon.slept = slept  # type: ignore[attr-defined]
    return daemon


def test_loop_ticks_every_30_seconds_with_the_injected_clock_and_sleep(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    one_off(env, T0 + timedelta(seconds=70), "Stand up")
    daemon = make_daemon(env)
    assert daemon.run(max_ticks=4) == 0
    assert daemon.slept == [30.0, 30.0, 30.0]  # no sleep after the last tick
    assert [x["title"] for x in env.lines()] == ["Stand up"]  # fired on the tick at T0+90
    assert repo.get_setting(env.db, "daemon_heartbeat_utc") == int((T0 + timedelta(seconds=90)).timestamp())


def test_loop_stops_gracefully_on_request(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    daemon = make_daemon(env)
    orig_sleep = daemon._sleep

    def sleeper(seconds: float) -> None:
        orig_sleep(seconds)
        daemon.request_stop()

    daemon._sleep = sleeper
    assert daemon.run() == 0
    assert daemon.ticks == 1


def test_sigterm_handler_requests_a_graceful_stop(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    daemon = make_daemon(env)
    previous = loop.install_signal_handlers(daemon)
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        assert daemon.stopping
        assert daemon.run() == 0 and daemon.ticks == 0
    finally:
        loop.restore_signal_handlers(previous)
    assert signal.getsignal(signal.SIGTERM) == previous[signal.SIGTERM]


def test_a_failing_tick_does_not_kill_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = make_env(tmp_path)
    daemon = make_daemon(env)
    calls = {"n": 0}
    real = loop.tick

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(loop, "tick", flaky)
    assert daemon.run(max_ticks=3) == 0
    assert calls["n"] == 3 and daemon.failed_ticks == 1


def test_refuses_to_start_when_schema_is_newer(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "app.db"
    conn = dbc.connect(path)
    conn.execute(f"PRAGMA user_version={migrate.latest_version() + 1}")
    conn.close()
    env_clock = FakeClock(T0)
    daemon = loop.Daemon(path, clock=env_clock, notifiers=[], sleep=lambda s: None)
    with pytest.raises(migrate.SchemaTooNewError):
        daemon.run(max_ticks=1)
    assert loop.main(["--db", str(path), "--max-ticks", "1"]) == 3
    assert "newer" in capsys.readouterr().err
    check = dbc.connect(path)
    assert check.execute("PRAGMA user_version").fetchone()[0] == migrate.latest_version() + 1
    assert check.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0  # untouched
    check.close()


def test_older_schema_is_migrated_not_refused(tmp_path: Path) -> None:
    path = tmp_path / "data" / "app.db"
    daemon = loop.Daemon(path, clock=FakeClock(T0), notifiers=[], sleep=lambda s: None)
    assert daemon.run(max_ticks=1) == 0
    conn = dbc.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == migrate.latest_version()
    conn.close()


def test_main_with_capture_notifier_and_cli_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "app.db"
    db = open_db(tmp_path)
    due = (datetime.now(UTC) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")  # 60-120 s ago
    rid = repo.insert_reminder(
        db, 1, title="Hydrate", fire_local=due, tz="UTC", time_mode="fixed_zone", **{"class": "explicit"}
    )
    db.close()
    assert rid == 1
    cap = tmp_path / "cap.jsonl"
    code = loop.main(["--db", str(path), "--capture", str(cap), "--max-ticks", "1", "--tick-seconds", "0"])
    assert code == 0
    rows = jsonl(cap)
    assert len(rows) == 1 and rows[0]["title"] == "Hydrate"
    # the CLI subcommand calls the same entry point
    from momentum import cli

    monkeypatch.setattr("momentum.daemon.loop.main", lambda argv=None: 17)
    assert cli.main(["daemon"]) == 17


def test_default_notifier_chain_is_dbus_then_notify_send() -> None:
    from momentum.daemon.notifiers import DbusNotifier, NotifySendNotifier

    chain = loop.default_notifiers()
    assert [type(n) for n in chain] == [DbusNotifier, NotifySendNotifier]


def test_daemon_makes_no_network_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[Any] = []
    guarded_connect, guarded_connect_ex = socket.socket.connect, socket.socket.connect_ex  # the conftest guard

    def spy(self: socket.socket, address: Any) -> Any:
        attempts.append(address)
        return guarded_connect(self, address)

    def spy_ex(self: socket.socket, address: Any) -> Any:
        attempts.append(address)
        return guarded_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", spy)
    monkeypatch.setattr(socket.socket, "connect_ex", spy_ex)
    env = make_env(tmp_path)
    one_off(env, T0, "Offline only")
    make_daemon(env).run(max_ticks=3)
    assert len(env.lines()) == 1 and attempts == []
    # the guard underneath is live: a non-loopback connection is refused
    s = socket.socket()
    try:
        with pytest.raises(RuntimeError, match="socket guard"):
            s.connect(("93.184.216.34", 80))
    finally:
        s.close()
    assert len(attempts) == 1


FORBIDDEN = {
    "httpx",
    "requests",
    "urllib",
    "urllib3",
    "http",
    "socket",
    "aiohttp",
    "openai",
    "anthropic",
    "smtplib",
    "ftplib",
    "websockets",
    "momentum.llm",
    "momentum.web",
    "momentum.planner",
}


def test_daemon_sources_never_import_network_or_llm_modules() -> None:
    package = Path(momentum.daemon.__file__).parent
    files = sorted(package.glob("*.py"))
    assert len(files) >= 7
    for file in files:
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                assert name not in FORBIDDEN and top not in FORBIDDEN, f"{file.name} imports {name}"
