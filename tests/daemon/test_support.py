"""Budget, quiet hours and DND helpers."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from dhelpers import T0, epoch, open_db

from momentum.config import Settings
from momentum.daemon import budget, dnd
from momentum.db import repo


def test_quiet_window_crosses_midnight_and_uses_zone() -> None:
    s = Settings()
    assert budget.in_quiet(datetime(2027, 1, 12, 21, 30, tzinfo=UTC), "UTC", s)
    assert budget.in_quiet(datetime(2027, 1, 13, 3, 0, tzinfo=UTC), "UTC", s)
    assert not budget.in_quiet(datetime(2027, 1, 13, 8, 0, tzinfo=UTC), "UTC", s)
    assert not budget.in_quiet(datetime(2027, 1, 12, 21, 29, tzinfo=UTC), "UTC", s)
    assert budget.in_quiet(datetime(2027, 1, 13, 3, 0, tzinfo=UTC), "America/New_York", s) is True  # 22:00 local
    assert not budget.in_quiet(datetime(2027, 1, 13, 3, 0, tzinfo=UTC), "Asia/Tokyo", s)  # 12:00 local


def test_soft_budget_counts_only_delivered_soft_rows_of_the_local_day(tmp_path: Path) -> None:
    db = open_db(tmp_path)
    s = Settings(nudge_budget=3)
    now = datetime(2027, 1, 12, 23, 30, tzinfo=UTC)
    assert budget.soft_remaining(db, now, "UTC", s) == 3
    base = {"kind": "reminder", "title": "t", "body": "b", "channel": "capture", "local_date": "2027-01-12"}
    repo.insert_notification(db, epoch(T0), soft=1, delivered_ok=1, **base)
    repo.insert_notification(db, epoch(T0), soft=0, delivered_ok=1, **base)  # explicit: not counted
    repo.insert_notification(db, epoch(T0), soft=1, delivered_ok=0, **base)  # failed: not counted
    repo.insert_notification(db, epoch(T0), soft=1, delivered_ok=1, **{**base, "local_date": "2027-01-11"})
    assert budget.soft_sent_today(db, now, "UTC") == 1
    assert budget.soft_remaining(db, now, "UTC", s) == 2
    # the same instant is already the 13th in Berlin, where nothing has been sent
    assert budget.soft_sent_today(db, now, "Europe/Berlin") == 0
    assert budget.soft_allowed(db, now, "UTC", s) == 0  # 23:30 is quiet
    assert budget.soft_allowed(db, datetime(2027, 1, 12, 15, 0, tzinfo=UTC), "UTC", s) == 2


class _Done:
    def __init__(self, out: str, code: int = 0) -> None:
        self.stdout, self.returncode = out, code


@pytest.mark.parametrize(("out", "expected"), [("true\n", False), ("false\n", True), ("garbage", None), ("", None)])
def test_dnd_parsing(out: str, expected: bool | None) -> None:
    assert dnd.dnd_active(runner=lambda argv: _Done(out)) is expected  # type: ignore[arg-type,return-value]


def test_dnd_command_and_failures() -> None:
    seen: list[list[str]] = []

    def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "true\n", "")

    assert dnd.dnd_active(runner=run) is False
    assert seen == [["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"]]

    def broken(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise OSError("no gsettings")

    assert dnd.dnd_active(runner=broken) is None
    assert dnd.dnd_active(runner=lambda argv: subprocess.CompletedProcess(argv, 1, "", "err")) is None
