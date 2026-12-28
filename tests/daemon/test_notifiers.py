"""Notifier implementations. D-Bus is exercised with an injected fake connection (no real bus)."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Any

import jeepney
import pytest
from dhelpers import T0, add_instance, add_reminder, epoch, jsonl, open_db

from momentum.clock import FakeClock
from momentum.daemon import notifiers as nt
from momentum.db import repo
from momentum.interfaces import Notification

EXPLICIT = Notification(
    kind="reminder", title="Take meds", body="Due at 08:00", soft=False, instance_id=7, actions=("Done", "Snooze 1 h")
)


def test_capture_notifier_writes_jsonl(tmp_path: Path) -> None:
    cap = nt.CaptureNotifier(tmp_path / "out" / "cap.jsonl")
    first = cap.send(EXPLICIT)
    second = cap.send(Notification(kind="digest", title="D", body="b", soft=True))
    assert first.ok and second.ok and second.server_id == (first.server_id or 0) + 1
    rows = jsonl(tmp_path / "out" / "cap.jsonl")
    assert [r["title"] for r in rows] == ["Take meds", "D"]
    assert rows[0] == {
        "kind": "reminder",
        "title": "Take meds",
        "body": "Due at 08:00",
        "soft": False,
        "instance_id": 7,
        "actions": ["Done", "Snooze 1 h"],
    }
    assert cap.read() == rows


def test_ntfy_is_disabled_and_raises() -> None:
    ntfy = nt.NtfyNotifier()
    assert ntfy.enabled is False
    with pytest.raises(nt.NotConfigured):
        ntfy.send(EXPLICIT)


def test_notify_send_uses_an_argument_list_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(nt.shutil, "which", lambda name: "/usr/bin/notify-send")
    monkeypatch.setattr(nt.subprocess, "run", fake_run)
    evil = Notification(kind="reminder", title="$(touch /tmp/pwn); rm -rf ~", body="`id` && x", soft=False)
    assert nt.NotifySendNotifier().send(evil).ok
    argv, kwargs = calls[0]
    assert isinstance(argv, list) and argv[0] == "/usr/bin/notify-send"
    assert "--app-name=Momentum" in argv
    assert argv[-3:] == ["--", evil.title, evil.body]  # data after `--`, never parsed as options
    assert kwargs.get("shell", False) is False and kwargs["timeout"] > 0


@pytest.mark.parametrize(
    ("raw", "want"),
    [(None, "Momentum"), ("Jarvis", "Jarvis"), ("  Friday ", "Friday"), ("", "Momentum"), ("--evil=1", "Momentum"),
     ("a\nb", "Momentum"), ("x" * 40, "Momentum")],
)  # fmt: skip
def test_app_name_can_be_given_by_the_launching_app(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, want: str
) -> None:
    """A reminder Jarvis fires is filed under Jarvis's name; anything odd falls back to Momentum."""
    if raw is None:
        monkeypatch.delenv(nt.APP_NAME_ENV, raising=False)
    else:
        monkeypatch.setenv(nt.APP_NAME_ENV, raw)
    assert nt.app_name() == want
    calls: list[list[str]] = []
    monkeypatch.setattr(nt.shutil, "which", lambda name: "/usr/bin/notify-send")
    monkeypatch.setattr(
        nt.subprocess, "run", lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
    )
    assert nt.NotifySendNotifier().send(EXPLICIT).ok
    assert f"--app-name={want}" in calls[0]


def test_notify_send_failures_return_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nt.shutil, "which", lambda name: None)
    result = nt.NotifySendNotifier().send(EXPLICIT)
    assert not result.ok and "notify-send" in (result.error or "")
    monkeypatch.setattr(nt.shutil, "which", lambda name: "/usr/bin/notify-send")
    monkeypatch.setattr(nt.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "no bus"))
    assert not nt.NotifySendNotifier().send(EXPLICIT).ok

    def boom(argv: list[str], **kw: Any) -> None:
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(nt.subprocess, "run", boom)
    assert not nt.NotifySendNotifier().send(EXPLICIT).ok


class FakeBus:
    """Stands in for a jeepney blocking connection."""

    def __init__(self, caps: list[str], notify_id: int = 41, fail: bool = False) -> None:
        self.caps, self.notify_id, self.fail = caps, notify_id, fail
        self.calls: list[Any] = []
        self.closed = False
        self.signals: list[Any] = []

    def send_and_get_reply(self, msg: Any, *, timeout: float | None = None) -> Any:
        self.calls.append(msg)
        member = msg.header.fields[jeepney.HeaderFields.member]
        if self.fail:
            return jeepney.new_error(msg, "org.freedesktop.DBus.Error.ServiceUnknown", "s", ("no server",))
        if member == "GetCapabilities":
            return jeepney.new_method_return(msg, "as", (self.caps,))
        if member == "Notify":
            return jeepney.new_method_return(msg, "u", (self.notify_id,))
        return jeepney.new_method_return(msg)

    def receive(self, *, timeout: float | None = None) -> Any:
        if self.signals:
            return self.signals.pop(0)
        raise TimeoutError

    def close(self) -> None:
        self.closed = True


def notify_call(bus: FakeBus) -> Any:
    return next(c for c in bus.calls if c.header.fields[jeepney.HeaderFields.member] == "Notify")


def test_dbus_notify_with_actions_when_server_advertises_them() -> None:
    bus = FakeBus(["body", "actions"], notify_id=41)
    notifier = nt.DbusNotifier(connect=lambda: bus)
    result = notifier.send(EXPLICIT)
    assert result.ok and result.server_id == 41
    msg = notify_call(bus)
    assert msg.header.fields[jeepney.HeaderFields.destination] == "org.freedesktop.Notifications"
    assert msg.header.fields[jeepney.HeaderFields.path] == "/org/freedesktop/Notifications"
    assert msg.header.fields[jeepney.HeaderFields.signature] == "susssasa{sv}i"
    app, replaces, _icon, summary, body, actions, hints, _timeout = msg.body
    assert (app, replaces, summary, body) == ("Momentum", 0, "Take meds", "Due at 08:00")
    assert actions == ["done", "Done", "snooze_1h", "Snooze 1 h"]
    assert isinstance(hints, dict)
    assert notifier.instance_for(41) == 7


def test_dbus_notify_has_no_actions_without_the_capability() -> None:
    bus = FakeBus(["body"])
    assert nt.DbusNotifier(connect=lambda: bus).send(EXPLICIT).ok
    assert notify_call(bus).body[5] == []
    digest = Notification(kind="digest", title="d", body="b", soft=True)
    bus2 = FakeBus(["actions"])
    assert nt.DbusNotifier(connect=lambda: bus2).send(digest).ok
    assert notify_call(bus2).body[5] == []  # nothing to offer on a digest


def test_dbus_capabilities_are_queried_once() -> None:
    bus = FakeBus(["actions"])
    notifier = nt.DbusNotifier(connect=lambda: bus)
    notifier.send(EXPLICIT)
    notifier.send(EXPLICIT)
    members = [c.header.fields[jeepney.HeaderFields.member] for c in bus.calls]
    assert members.count("GetCapabilities") == 1 and members.count("Notify") == 2


def test_dbus_errors_never_raise() -> None:
    bus = FakeBus([], fail=True)
    result = nt.DbusNotifier(connect=lambda: bus).send(EXPLICIT)
    assert not result.ok and result.error

    def no_bus() -> Any:
        raise OSError("no session bus")

    notifier = nt.DbusNotifier(connect=no_bus)
    result = notifier.send(EXPLICIT)
    assert not result.ok and "no session bus" in (result.error or "")


def test_dbus_reconnects_after_a_failure() -> None:
    buses = [FakeBus([], fail=True), FakeBus(["actions"])]
    notifier = nt.DbusNotifier(connect=lambda: buses.pop(0))
    assert not notifier.send(EXPLICIT).ok
    assert notifier.send(EXPLICIT).ok


def action_signal(server_id: int, key: str) -> Any:
    addr = jeepney.DBusAddress("/org/freedesktop/Notifications", interface="org.freedesktop.Notifications")
    return jeepney.new_signal(addr, "ActionInvoked", "us", (server_id, key))


def test_action_listener_updates_db_through_conditional_updates(tmp_path: Path) -> None:
    db = open_db(tmp_path)
    rid = add_reminder(db)
    done_id = add_instance(db, rid, T0, key="a", status="delivered")
    snooze_id = add_instance(db, rid, T0, key="b", status="delivered")
    clock = FakeClock(T0)
    mapping = {101: done_id, 102: snooze_id}
    listener = nt.ActionListener(tmp_path / "app.db", clock, mapping.get, connect=lambda: FakeBus([]), user_tz="UTC")
    other = nt.dbc.connect(tmp_path / "app.db")
    try:
        assert listener.handle_message(other, action_signal(101, "done"))
        assert listener.handle_message(other, action_signal(102, "snooze_1h"))
        assert not listener.handle_message(other, action_signal(999, "done"))  # unknown notification
        assert not listener.handle_message(other, action_signal(101, "snooze_1h"))  # already acknowledged
        unrelated = jeepney.new_signal(
            jeepney.DBusAddress("/x", interface="org.freedesktop.Notifications"), "NotificationClosed", "uu", (101, 1)
        )
        assert not listener.handle_message(other, unrelated)
    finally:
        other.close()
    assert repo.get_instance(db, done_id)["status"] == "acknowledged"  # type: ignore[index]
    snoozed = repo.get_instance(db, snooze_id)
    assert snoozed is not None and snoozed["status"] == "pending" and snoozed["due_utc"] == epoch(T0) + 3600


def test_action_listener_thread_runs_and_stops(tmp_path: Path) -> None:
    db = open_db(tmp_path)
    rid = add_reminder(db)
    iid = add_instance(db, rid, T0, status="delivered")
    bus = FakeBus([])
    bus.signals.append(action_signal(5, "done"))
    listener = nt.ActionListener(tmp_path / "app.db", FakeClock(T0), {5: iid}.get, connect=lambda: bus, user_tz="UTC")
    listener.start()
    deadline = threading.Event()
    for _ in range(100):
        row = repo.get_instance(db, iid)
        if row is not None and row["status"] == "acknowledged":
            break
        deadline.wait(0.05)
    listener.stop()
    row = repo.get_instance(db, iid)
    assert row is not None and row["status"] == "acknowledged"
    assert bus.closed
    # the listener subscribed to ActionInvoked first
    assert any(c.header.fields[jeepney.HeaderFields.member] == "AddMatch" for c in bus.calls)


def test_notification_server_ids_are_bounded() -> None:
    notifier = nt.DbusNotifier(connect=lambda: FakeBus(["actions"], notify_id=1))
    for i in range(nt.MAX_TRACKED + 50):
        notifier._remember(i, i)
    assert len(notifier._ids) == nt.MAX_TRACKED
    assert notifier.instance_for(0) is None and notifier.instance_for(nt.MAX_TRACKED + 49) == nt.MAX_TRACKED + 49
