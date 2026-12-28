"""Wave 14: `momentum daemon` passes its options through (the console starts it with --db / --capture in tests)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from momentum import cli


def test_daemon_options_reach_the_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    import momentum.daemon.loop as loop

    monkeypatch.setattr(loop, "main", lambda argv=None: seen.append(list(argv or [])) or 0)
    assert cli.main(["daemon", "--capture", "/tmp/x.jsonl", "--tick-seconds", "0.5"]) == 0
    assert seen == [["--capture", "/tmp/x.jsonl", "--tick-seconds", "0.5"]]


def test_bare_daemon_still_runs_with_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    import momentum.daemon.loop as loop

    monkeypatch.setattr(loop, "main", lambda argv=None: seen.append(list(argv or [])) or 0)
    assert cli.main(["daemon"]) == 0
    assert seen == [[]]


def test_daemon_capture_run_fires_a_due_reminder_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through the CLI: a fresh database, one reminder due a minute ago, two ticks, one capture line."""
    import sqlite3
    from datetime import datetime, timedelta

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    db = tmp_path / "data" / "app.db"
    cap = tmp_path / "cap.jsonl"
    assert cli.main(["daemon", "--db", str(db), "--max-ticks", "1", "--capture", str(cap)]) == 0  # creates the schema
    conn = sqlite3.connect(db)
    zone = conn.execute("SELECT value_json FROM settings WHERE key='current_tz'").fetchone()
    from momentum.timeutil.zones import current_zone

    tz = json.loads(zone[0]) if zone else current_zone()
    from zoneinfo import ZoneInfo

    fire = (datetime.now(ZoneInfo(tz)) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")
    conn.execute(
        "INSERT INTO reminders(title,fire_local,tz,time_mode,class,active,created_utc) VALUES(?,?,?,?,?,?,?)",
        ("stretch", fire, tz, "floating", "explicit", 1, 0),
    )
    conn.commit()
    conn.close()
    fast = ["--max-ticks", "2", "--tick-seconds", "0.05", "--capture", str(cap)]
    for _ in range(2):  # a second run (a restart) must not send it again
        assert cli.main(["daemon", "--db", str(db), *fast]) == 0
    lines = [json.loads(x) for x in cap.read_text().splitlines()]
    assert len([x for x in lines if "stretch" in (x["title"] + x["body"])]) == 1, lines
