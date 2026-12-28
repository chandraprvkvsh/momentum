"""Notifier implementations (PLAN section 5.2).

- `DbusNotifier`     org.freedesktop.Notifications.Notify over the session bus (jeepney). Buttons
                     "Done", "Snooze 10 min" and "Snooze 1 h" are only offered when the server advertises `actions`.
- `ActionListener`   a small reader with its own bus connection and its own SQLite connection; it
                     turns ActionInvoked signals into conditional DB updates.
- `NotifySendNotifier`  fallback: `notify-send` with an argument list (no shell).
- `CaptureNotifier`  appends JSONL (tests and desktop checks).
- `NtfyNotifier`     disabled stub; raises NotConfigured.
- `LinkedNotification`  a notification that carries a same-site path (the Today proposal list). Clicking the
                     banner (the `default` action) opens it with `xdg-open` on the local web address.

Notifiers never raise for delivery problems; they return `DeliveryResult(ok=False, error=...)`.
Only the ntfy stub raises, by design, and the tick treats any exception as a failed delivery.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from momentum.clock import Clock
from momentum.daemon import snooze
from momentum.db import connection as dbc
from momentum.interfaces import DeliveryResult, Notification
from momentum.timeutil.zones import current_zone

__all__ = [
    "ACTION_KEYS",
    "APP_NAME",
    "DEFAULT_WEB_URL",
    "MAX_TRACKED",
    "OPEN_KEY",
    "ActionListener",
    "CaptureNotifier",
    "DbusNotifier",
    "LinkedNotification",
    "NotConfigured",
    "NotifySendNotifier",
    "NtfyNotifier",
    "xdg_open",
]

log = logging.getLogger(__name__)

APP_NAME = "Momentum"
APP_NAME_ENV = "MOMENTUM_NOTIFY_APP_NAME"
_APP_NAME_OK = re.compile(r"[\w][\w '\-]{0,23}")


def app_name() -> str:
    """The name notifications are filed under: "Momentum", or the name the launching app gives in
    MOMENTUM_NOTIFY_APP_NAME (Jarvis starts the daemon as its reminder clock and passes its own name)."""
    raw = os.environ.get(APP_NAME_ENV, "").strip()
    return raw if _APP_NAME_OK.fullmatch(raw) else APP_NAME


ACTION_KEYS = {
    "Done": snooze.ACTION_DONE,
    "Snooze 10 min": snooze.ACTION_SNOOZE_10M,
    "Snooze 1 h": snooze.ACTION_SNOOZE_1H,
}
MAX_TRACKED = 256
OPEN_KEY = "default"
"""The freedesktop key for a click on the banner itself."""
OPEN_LABEL = "Open"
DEFAULT_WEB_URL = "http://127.0.0.1:8765"
"""Where `momentum serve` listens by default. A different `--port` means the click opens the wrong address."""
_BUS_NAME = "org.freedesktop.Notifications"
_BUS_PATH = "/org/freedesktop/Notifications"
_CALL_TIMEOUT_S = 5.0


class NotConfigured(RuntimeError):
    """The notifier is disabled or missing its configuration."""


@dataclass(frozen=True, slots=True)
class LinkedNotification(Notification):
    """A notification with a same-site path to open when it is clicked (for example `/#adjustments`)."""

    open_path: str | None = None


def _safe_path(path: object) -> str | None:
    """Only a same-site absolute path: never a full URL, a scheme, a protocol-relative link or a control character."""
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return None
    if any(ord(ch) < 32 or ch in "\\ " for ch in path):
        return None
    return path


def xdg_open(url: str) -> None:
    """Open a URL in the default browser. No shell; quietly does nothing when `xdg-open` is missing."""
    exe = shutil.which("xdg-open")
    if exe is None:
        return
    try:
        subprocess.run([exe, url], capture_output=True, timeout=_CALL_TIMEOUT_S, check=False)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        log.warning("xdg-open failed", exc_info=True)


# --------------------------------------------------------------------------- capture


class CaptureNotifier:
    """Appends one JSON object per notification to a file. Used by tests and the desktop check."""

    channel = "capture"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._count = 0

    def send(self, notification: Notification) -> DeliveryResult:
        record = {
            "kind": notification.kind,
            "title": notification.title,
            "body": notification.body,
            "soft": notification.soft,
            "instance_id": notification.instance_id,
            "actions": list(notification.actions),
        }
        open_path = getattr(notification, "open_path", None)
        if open_path is not None:
            record["open_path"] = open_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._count += 1
        return DeliveryResult(ok=True, server_id=self._count)

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------------------- ntfy (disabled)


class NtfyNotifier:
    """Placeholder for an opt-in ntfy channel. Disabled: sending raises NotConfigured."""

    channel = "ntfy"
    enabled = False

    def send(self, notification: Notification) -> DeliveryResult:
        raise NotConfigured("ntfy is disabled; nothing leaves this machine unless you turn it on")


# --------------------------------------------------------------------------- notify-send


class NotifySendNotifier:
    """Fallback notifier using the `notify-send` binary. No actions, no shell."""

    channel = "desktop"

    def send(self, notification: Notification) -> DeliveryResult:
        exe = shutil.which("notify-send")
        if exe is None:
            return DeliveryResult(ok=False, error="notify-send not found")
        argv = [exe, f"--app-name={app_name()}", "--", notification.title, notification.body]
        try:
            done = subprocess.run(  # noqa: S603 - argument list, no shell
                argv, capture_output=True, text=True, timeout=_CALL_TIMEOUT_S, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return DeliveryResult(ok=False, error=f"notify-send: {exc}")
        if done.returncode != 0:
            return DeliveryResult(ok=False, error=f"notify-send exited {done.returncode}: {done.stderr.strip()[:200]}")
        return DeliveryResult(ok=True)


# --------------------------------------------------------------------------- D-Bus


def _jeepney() -> Any:
    return importlib.import_module("jeepney")


def open_session_bus() -> Any:
    """A blocking jeepney connection to the session bus."""
    blocking = importlib.import_module("jeepney.io.blocking")
    return blocking.open_dbus_connection(bus="SESSION")


def _notifications_address() -> Any:
    return _jeepney().DBusAddress(_BUS_PATH, bus_name=_BUS_NAME, interface=_BUS_NAME)


def _is_error(reply: Any) -> bool:
    return bool(reply.header.message_type.name == "error")


class DbusNotifier:
    """Shows a notification through the freedesktop notification server."""

    channel = "desktop"

    def __init__(self, connect: Callable[[], Any] = open_session_bus) -> None:
        self._connect = connect
        self._conn: Any = None
        self._caps: frozenset[str] | None = None
        self._ids: OrderedDict[int, int] = OrderedDict()
        self._links: OrderedDict[int, str] = OrderedDict()
        self._lock = threading.Lock()

    # -- server id -> instance id, used by ActionListener

    def _remember(self, server_id: int, instance_id: int) -> None:
        with self._lock:
            self._ids[server_id] = instance_id
            self._ids.move_to_end(server_id)
            while len(self._ids) > MAX_TRACKED:
                self._ids.popitem(last=False)

    def instance_for(self, server_id: int) -> int | None:
        with self._lock:
            return self._ids.get(server_id)

    def _remember_link(self, server_id: int, path: str) -> None:
        with self._lock:
            self._links[server_id] = path
            self._links.move_to_end(server_id)
            while len(self._links) > MAX_TRACKED:
                self._links.popitem(last=False)

    def link_for(self, server_id: int) -> str | None:
        with self._lock:
            return self._links.get(server_id)

    # -- connection

    def _connection(self) -> Any:
        if self._conn is None:
            self._conn = self._connect()
            self._caps = None
        return self._conn

    def _drop_connection(self) -> None:
        conn, self._conn, self._caps = self._conn, None, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                log.debug("closing the bus connection failed", exc_info=True)

    def _capabilities(self, conn: Any) -> frozenset[str]:
        if self._caps is None:
            msg = _jeepney().new_method_call(_notifications_address(), "GetCapabilities")
            reply = conn.send_and_get_reply(msg, timeout=_CALL_TIMEOUT_S)
            self._caps = frozenset() if _is_error(reply) else frozenset(reply.body[0])
        return self._caps

    # -- Notifier

    def send(self, notification: Notification) -> DeliveryResult:
        try:
            conn = self._connection()
            actions: list[str] = []
            if notification.actions and "actions" in self._capabilities(conn):
                for label in notification.actions:
                    key = ACTION_KEYS.get(label)
                    if key is not None:
                        actions.extend([key, label])
            link = _safe_path(getattr(notification, "open_path", None))
            if link is not None and "actions" in self._capabilities(conn):
                actions.extend([OPEN_KEY, OPEN_LABEL])
            hints = {"urgency": ("y", 1)}
            msg = _jeepney().new_method_call(
                _notifications_address(),
                "Notify",
                "susssasa{sv}i",
                (app_name(), 0, "", notification.title, notification.body, actions, hints, -1),
            )
            reply = conn.send_and_get_reply(msg, timeout=_CALL_TIMEOUT_S)
            if _is_error(reply):
                self._drop_connection()
                return DeliveryResult(ok=False, error=f"Notify failed: {reply.body[0] if reply.body else 'error'}")
            server_id = int(reply.body[0])
            if notification.instance_id is not None and actions:
                self._remember(server_id, notification.instance_id)
            if link is not None and OPEN_KEY in actions:
                self._remember_link(server_id, link)
            return DeliveryResult(ok=True, server_id=server_id)
        except Exception as exc:
            self._drop_connection()
            return DeliveryResult(ok=False, error=f"dbus: {exc}")

    def close(self) -> None:
        self._drop_connection()


class ActionListener:
    """Reads ActionInvoked signals on its own bus connection and updates the DB conditionally."""

    def __init__(
        self,
        db_path: str | Path,
        clock: Clock,
        lookup: Callable[[int], int | None],
        *,
        connect: Callable[[], Any] = open_session_bus,
        user_tz: str | None = None,
        link_lookup: Callable[[int], str | None] | None = None,
        opener: Callable[[str], object] = xdg_open,
        base_url: str = DEFAULT_WEB_URL,
    ) -> None:
        self._db_path = db_path
        self._clock = clock
        self._lookup = lookup
        self._connect = connect
        self._user_tz = user_tz
        self._link_lookup = link_lookup
        self._opener = opener
        self._base_url = base_url.rstrip("/")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="momentum-actions", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _tz(self, db: sqlite3.Connection) -> str:
        if self._user_tz:
            return self._user_tz
        from momentum.db import repo

        return str(repo.get_setting(db, "current_tz") or current_zone())

    def handle_message(self, db: sqlite3.Connection, msg: Any) -> bool:
        """Apply one bus message; True when it was an ActionInvoked that changed an instance."""
        jp = _jeepney()
        fields = msg.header.fields
        if (
            msg.header.message_type.name != "signal"
            or fields.get(jp.HeaderFields.member) != "ActionInvoked"
            or fields.get(jp.HeaderFields.interface) != _BUS_NAME
        ):
            return False
        server_id, action = msg.body
        if str(action) == OPEN_KEY and self._link_lookup is not None:
            path = _safe_path(self._link_lookup(int(server_id)))
            if path is None:
                return False
            self._opener(self._base_url + path)
            return True
        instance_id = self._lookup(int(server_id))
        if instance_id is None:
            return False
        now_s = int(self._clock.now_utc().timestamp())
        return snooze.handle_action(db, instance_id, str(action), now_s, self._tz(db))

    def _run(self) -> None:
        db: sqlite3.Connection | None = None
        conn: Any = None
        try:
            jp = _jeepney()
            conn = self._connect()
            rule = jp.MatchRule(type="signal", interface=_BUS_NAME, member="ActionInvoked", path=_BUS_PATH)
            conn.send_and_get_reply(jp.message_bus.AddMatch(rule), timeout=_CALL_TIMEOUT_S)
            db = dbc.connect(self._db_path)
            while not self._stop.is_set():
                try:
                    msg = conn.receive(timeout=0.5)
                except TimeoutError:
                    continue
                try:
                    self.handle_message(db, msg)
                except Exception:
                    log.exception("could not apply a notification action")
        except Exception:
            log.exception("the notification action listener stopped")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    log.debug("closing the listener connection failed", exc_info=True)
            if db is not None:
                db.close()
