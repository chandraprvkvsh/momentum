"""The long-lived daemon loop and the `momentum daemon` entry point.

A 30 s tick driven by an injectable clock and sleep. The default sleep is `Event.wait`, which uses
the monotonic clock, so a suspended laptop wakes up and ticks within about 30 s, after which the
catch-up rules apply. SIGTERM and SIGINT stop the loop gracefully after the current tick. The
daemon refuses to start when the database schema is newer than this code, and never calls the LLM
or the network.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType
from typing import Any

from momentum import paths
from momentum.clock import Clock, SystemClock
from momentum.config import ConfigError, Settings, load_settings
from momentum.daemon.notifiers import ActionListener, CaptureNotifier, DbusNotifier, NotifySendNotifier
from momentum.daemon.tick import tick
from momentum.db import connection as dbc
from momentum.db import migrate
from momentum.interfaces import Notifier
from momentum.logging_setup import setup_logging

__all__ = [
    "Daemon",
    "default_notifiers",
    "install_signal_handlers",
    "main",
    "restore_signal_handlers",
]

log = logging.getLogger(__name__)

TICK_SECONDS = 30.0
EXIT_SCHEMA_TOO_NEW = 3
EXIT_CONFIG = 2
_HANDLED_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def default_notifiers() -> list[Notifier]:
    """D-Bus first, `notify-send` as the fallback."""
    return [DbusNotifier(), NotifySendNotifier()]


class Daemon:
    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Clock | None = None,
        notifiers: Sequence[Notifier] | None = None,
        settings: Settings | None = None,
        sleep: Callable[[float], object] | None = None,
        interval: float = TICK_SECONDS,
        system_zone: Callable[[], str] | None = None,
        dnd_probe: Callable[[], bool | None] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.clock: Clock = clock or SystemClock()
        self.notifiers: Sequence[Notifier] = default_notifiers() if notifiers is None else notifiers
        self.settings = settings if settings is not None else load_settings()
        self.interval = interval
        self._stop = threading.Event()
        self._sleep: Callable[[float], object] = sleep or self._stop.wait
        self._system_zone = system_zone
        self._dnd_probe = dnd_probe
        self.ticks = 0
        self.failed_ticks = 0

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def request_stop(self, *_: object) -> None:
        self._stop.set()

    def _open(self) -> Any:
        """Connect, refuse a newer schema, migrate an older one (the web process may not have run yet)."""
        conn = dbc.connect(self.db_path)
        try:
            migrate.assert_schema_supported(conn)
            migrate.migrate(conn, backups_dir=self.db_path.parent / "backups", now=self.clock.now_utc())
        except BaseException:
            conn.close()
            raise
        return conn

    def run(self, max_ticks: int | None = None, max_seconds: float | None = None) -> int:
        """Tick until stopped. Raises SchemaTooNewError before doing anything on a newer database."""
        conn = self._open()
        deadline = None if max_seconds is None else time.monotonic() + max_seconds
        try:
            while not self.stopping:
                try:
                    tick(
                        conn,
                        self.clock,
                        self.notifiers,
                        self.settings,
                        system_zone=self._system_zone,
                        dnd_probe=self._dnd_probe,
                    )
                except Exception:
                    self.failed_ticks += 1
                    log.exception("tick failed; trying again next time")
                self.ticks += 1
                if max_ticks is not None and self.ticks >= max_ticks:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                self._sleep(self.interval)
        finally:
            conn.close()
        return 0


def install_signal_handlers(daemon: Daemon) -> dict[int, Any]:
    """Route SIGTERM and SIGINT to a graceful stop. Returns the previous handlers."""
    previous: dict[int, Any] = {}
    for number in _HANDLED_SIGNALS:
        previous[number] = signal.signal(number, _handler(daemon))
    return previous


def _handler(daemon: Daemon) -> Callable[[int, FrameType | None], None]:
    def handle(signum: int, frame: FrameType | None) -> None:
        daemon.request_stop()

    return handle


def restore_signal_handlers(previous: dict[int, Any]) -> None:
    for number, handler in previous.items():
        signal.signal(number, handler)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="momentum daemon", description="Run the reminder daemon.")
    parser.add_argument("--db", type=Path, default=None, help="database file (default: the app data directory)")
    parser.add_argument("--tick-seconds", type=float, default=TICK_SECONDS, help=argparse.SUPPRESS)
    parser.add_argument("--max-ticks", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--max-seconds", type=float, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--capture", type=Path, default=None, help=argparse.SUPPRESS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `momentum daemon` and `python -m momentum.daemon.loop`."""
    args = _parser().parse_args(list(argv) if argv is not None else sys.argv[1:])
    setup_logging()
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"momentum daemon: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    notifiers: list[Notifier] = [CaptureNotifier(args.capture)] if args.capture else default_notifiers()
    db_path = args.db or paths.db_path()
    daemon = Daemon(db_path, notifiers=notifiers, settings=settings, interval=args.tick_seconds)
    listener: ActionListener | None = None
    for notifier in notifiers:
        if isinstance(notifier, DbusNotifier):
            listener = ActionListener(db_path, daemon.clock, notifier.instance_for, link_lookup=notifier.link_for)
            listener.start()
            break
    previous = install_signal_handlers(daemon) if threading.current_thread() is threading.main_thread() else {}
    try:
        return daemon.run(max_ticks=args.max_ticks, max_seconds=args.max_seconds)
    except migrate.SchemaTooNewError as exc:
        print(f"momentum daemon: refusing to start: {exc}", file=sys.stderr)
        return EXIT_SCHEMA_TOO_NEW
    finally:
        if listener is not None:
            listener.stop()
        restore_signal_handlers(previous)


if __name__ == "__main__":
    sys.exit(main())
