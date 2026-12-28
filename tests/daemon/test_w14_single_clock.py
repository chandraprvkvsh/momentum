"""Wave 14: one reminder clock per database, whoever started it.

Jarvis has more than one way to start `momentum daemon` (jarvis.service, the console, the old momentum.service). Real
processes here: two daemons on ONE database in a temp HOME, a fake `notify-send` first on PATH and no session bus.
Only the first one ticks; the second stands by, sends nothing, and takes over when the first stops."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from momentum.daemon import loop

SRC = Path(__file__).resolve().parents[2] / "src"
CORE = Path(__file__).resolve().parents[3] / "libs" / "core" / "src"
FAST = ["--tick-seconds", "0.2"]


def _wait(cond: Callable[[], Any], timeout: float = 30.0) -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := cond():
            return got
        time.sleep(0.1)
    return cond()


class Box:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.bin = tmp / "bin"
        self.log = tmp / "notify.log"
        self.db = self.home / "data" / "momentum" / "app.db"
        self.procs: list[subprocess.Popen[bytes]] = []
        self.bin.mkdir()
        self.home.mkdir()
        fake = self.bin / "notify-send"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.log}'\n")
        fake.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONPATH": f"{SRC}:{CORE}",
        }  # no DBUS_SESSION_BUS_ADDRESS, no DISPLAY: the notifier chain falls through to notify-send

    def argv(self, *more: str) -> list[str]:
        return [sys.executable, "-m", "momentum", "daemon", *FAST, *more]

    def init(self) -> None:
        done = subprocess.run(self.argv("--max-ticks", "1"), env=self.env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0 and self.db.exists(), done.stderr[-500:]

    def spawn(self) -> subprocess.Popen[bytes]:
        err = (self.tmp / f"daemon{len(self.procs)}.err").open("wb")
        p = subprocess.Popen(self.argv(), env=self.env, stdout=subprocess.DEVNULL, stderr=err)
        self.procs.append(p)
        return p

    def err(self, i: int) -> str:
        return (self.tmp / f"daemon{i}.err").read_text(errors="replace")

    def add(self, title: str) -> None:
        conn = sqlite3.connect(self.db, isolation_level=None, timeout=10)
        try:
            conn.execute(
                "INSERT INTO reminders(title,fire_local,tz,time_mode,class,active,created_utc) VALUES(?,?,?,?,?,?,?)",
                (title, datetime.now().astimezone().strftime("%Y-%m-%dT%H:%M"), "UTC", "floating", "explicit", 1, 0),
            )
        finally:
            conn.close()

    def lines(self, needle: str) -> list[str]:
        if not self.log.exists():
            return []
        return [x for x in self.log.read_text().splitlines() if needle in x]

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.procs:
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.fixture
def box(tmp_path: Path) -> Iterator[Box]:
    b = Box(tmp_path)
    b.init()
    try:
        yield b
    finally:
        b.stop()


def test_two_daemons_on_one_database_fire_a_reminder_once(box: Box) -> None:
    first = box.spawn()
    assert _wait(lambda: loop.clock_holder(box.db) == first.pid), box.err(0)[-500:]
    second = box.spawn()
    assert _wait(lambda: "standing by" in box.err(1)), box.err(1)[-500:]
    box.add("call the bank")
    assert _wait(lambda: box.lines("call the bank")), (box.err(0)[-300:], box.err(1)[-300:])
    time.sleep(1.5)  # several more ticks of both: still one
    assert len(box.lines("call the bank")) == 1, box.log.read_text()
    assert first.poll() is None and second.poll() is None  # the second is alive, on standby, not crash-looping
    assert loop.clock_holder(box.db) == first.pid


def test_the_standby_takes_over_when_the_clock_stops_and_does_not_repeat(box: Box) -> None:
    first = box.spawn()
    assert _wait(lambda: loop.clock_holder(box.db) == first.pid)
    second = box.spawn()
    assert _wait(lambda: "standing by" in box.err(1))
    box.add("water the plants")
    assert _wait(lambda: box.lines("water the plants"))
    first.kill()  # not a clean stop: the lock must not outlive the process
    first.wait(10)
    assert _wait(lambda: loop.clock_holder(box.db) == second.pid), box.err(1)[-500:]
    box.add("stand up")
    assert _wait(lambda: box.lines("stand up")), box.err(1)[-500:]
    time.sleep(1.0)
    assert len(box.lines("stand up")) == 1 and len(box.lines("water the plants")) == 1, box.log.read_text()


def test_a_standby_stops_at_once_on_sigterm(box: Box) -> None:
    first = box.spawn()
    assert _wait(lambda: loop.clock_holder(box.db) == first.pid)
    second = box.spawn()
    assert _wait(lambda: "standing by" in box.err(1))
    second.send_signal(signal.SIGTERM)
    assert second.wait(10) == 0
    assert first.poll() is None and loop.clock_holder(box.db) == first.pid


def test_a_bounded_run_gives_up_quietly_while_another_clock_runs(box: Box, monkeypatch: pytest.MonkeyPatch) -> None:
    first = box.spawn()
    assert _wait(lambda: loop.clock_holder(box.db) == first.pid)
    before = len(box.lines(""))
    for k, v in box.env.items():
        if k != "PYTHONPATH":
            monkeypatch.setenv(k, v)
    started = time.monotonic()
    assert loop.main(["--db", str(box.db), "--max-seconds", "0.6", *FAST]) == 0
    assert time.monotonic() - started < 10
    assert len(box.lines("")) == before


def test_other_databases_are_not_blocked(box: Box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = box.spawn()
    assert _wait(lambda: loop.clock_holder(box.db) == first.pid)
    for k, v in box.env.items():
        if k != "PYTHONPATH":
            monkeypatch.setenv(k, v)
    other = tmp_path / "other" / "app.db"
    cap = tmp_path / "cap.jsonl"
    assert loop.main(["--db", str(other), "--max-ticks", "1", "--capture", str(cap)]) == 0
    assert other.exists() and loop.clock_holder(other) is None  # released when it ended


def test_no_holder_when_nothing_runs(tmp_path: Path) -> None:
    assert loop.clock_holder(tmp_path / "nope" / "app.db") is None
    assert os.listdir(tmp_path) == []  # asking never creates files
