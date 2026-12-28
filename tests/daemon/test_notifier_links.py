"""A notification can carry a link into the app (the Today proposal list). Clicking it opens that page."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import jeepney
import pytest
from dhelpers import T0, jsonl, open_db
from test_notifiers import FakeBus, action_signal, notify_call

from momentum.clock import FakeClock
from momentum.daemon import notifiers as nt
from momentum.interfaces import Notification

LINKED = nt.LinkedNotification(
    kind="review_prompt", title="Suggested adjustments", body="b", soft=True, open_path="/#adjustments"
)
BASE = "http://127.0.0.1:8765"


def test_a_linked_notification_is_still_a_notification() -> None:
    assert isinstance(LINKED, Notification) and LINKED.open_path == "/#adjustments"
    assert nt.LinkedNotification(kind="digest", title="t", body="b", soft=True).open_path is None


def test_the_capture_record_carries_the_link_only_when_there_is_one(tmp_path: Path) -> None:
    cap = nt.CaptureNotifier(tmp_path / "c.jsonl")
    cap.send(LINKED)
    cap.send(Notification(kind="digest", title="d", body="b", soft=True))
    rows = jsonl(tmp_path / "c.jsonl")
    assert rows[0]["open_path"] == "/#adjustments"
    assert "open_path" not in rows[1]


def test_dbus_offers_a_default_click_action_and_remembers_the_link() -> None:
    bus = FakeBus(["body", "actions"], notify_id=55)
    notifier = nt.DbusNotifier(connect=lambda: bus)
    assert notifier.send(LINKED).ok
    assert notify_call(bus).body[5] == ["default", "Open"]
    assert notifier.link_for(55) == "/#adjustments"
    assert notifier.instance_for(55) is None


def test_dbus_without_the_actions_capability_offers_nothing() -> None:
    bus = FakeBus(["body"], notify_id=56)
    notifier = nt.DbusNotifier(connect=lambda: bus)
    assert notifier.send(LINKED).ok
    assert notify_call(bus).body[5] == [] and notifier.link_for(56) is None


def test_remembered_links_are_bounded() -> None:
    notifier = nt.DbusNotifier(connect=lambda: FakeBus(["actions"]))
    for i in range(nt.MAX_TRACKED + 10):
        notifier._remember_link(i, "/")
    assert notifier.link_for(0) is None and notifier.link_for(nt.MAX_TRACKED + 9) == "/"


def listener(tmp_path: Path, links: dict[int, str], opened: list[str]) -> nt.ActionListener:
    return nt.ActionListener(
        tmp_path / "app.db",
        FakeClock(T0),
        {}.get,
        connect=lambda: FakeBus([]),
        user_tz="UTC",
        link_lookup=links.get,
        opener=opened.append,
        base_url=BASE,
    )


def test_clicking_the_notification_opens_the_today_page(tmp_path: Path) -> None:
    db = open_db(tmp_path)
    opened: list[str] = []
    lst = listener(tmp_path, {41: "/#adjustments"}, opened)
    assert lst.handle_message(db, action_signal(41, "default"))
    assert opened == [f"{BASE}/#adjustments"]
    assert lst.handle_message(db, action_signal(41, "done")) is False, "only the default click opens a link"


@pytest.mark.parametrize("path", ["//evil.example/x", "http://evil.example/", "javascript:alert(1)", "", "x", "/a\nb"])
def test_only_same_site_paths_are_ever_opened(tmp_path: Path, path: str) -> None:
    db = open_db(tmp_path)
    opened: list[str] = []
    assert listener(tmp_path, {9: path}, opened).handle_message(db, action_signal(9, "default")) is False
    assert opened == []


def test_unknown_notifications_and_other_signals_open_nothing(tmp_path: Path) -> None:
    db = open_db(tmp_path)
    opened: list[str] = []
    lst = listener(tmp_path, {41: "/"}, opened)
    assert lst.handle_message(db, action_signal(99, "default")) is False
    closed = jeepney.new_signal(
        jeepney.DBusAddress("/x", interface="org.freedesktop.Notifications"), "NotificationClosed", "uu", (41, 1)
    )
    assert lst.handle_message(db, closed) is False
    assert opened == []


def test_the_default_opener_uses_xdg_open_with_an_argument_list(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(nt.shutil, "which", lambda name: "/usr/bin/xdg-open")
    monkeypatch.setattr(
        nt.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)) or subprocess.CompletedProcess(argv, 0)
    )
    nt.xdg_open(f"{BASE}/#adjustments")
    argv, kwargs = calls[0]
    assert argv == ["/usr/bin/xdg-open", f"{BASE}/#adjustments"]
    assert kwargs.get("shell", False) is False and kwargs["timeout"] > 0
    monkeypatch.setattr(nt.shutil, "which", lambda name: None)
    nt.xdg_open(BASE)  # no xdg-open: quietly does nothing
    assert len(calls) == 1
