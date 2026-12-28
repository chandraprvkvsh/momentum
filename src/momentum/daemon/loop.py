"""The long-lived daemon loop and the `momentum daemon` entry point.

A 30 s tick driven by an injectable clock and sleep. The default sleep is `Event.wait`, which uses
the monotonic clock, so a suspended laptop wakes up and ticks within about 30 s, after which the
catch-up rules apply. SIGTERM and SIGINT stop the loop gracefully after the current tick. The
daemon refuses to start when the database schema is newer than this code, and never calls the LLM
or the network.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import FrameType
from typing import IO, Any

from momentum import paths
from momentum.clock import Clock, SystemClock
from momentum.config import ConfigError, Settings, load_settings
from momentum.daemon.notifiers import ActionListener, CaptureNotifier, DbusNotifier, NotifySendNotifier
from momentum.daemon.tick import tick
from momentum.db import connection as dbc
from momentum.db import migrate, startup
from momentum.interfaces import Notifier
from momentum.logging_setup import setup_logging
from momentum.services import context

__all__ = [
    "Daemon",
    "clock_holder",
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
STANDBY_POLL_SECONDS = 2.0


def _lock_path(db_path: Path) -> Path:
    return db_path.parent / (db_path.name + ".daemon.lock")


def _flock(fh: IO[str], *, wait: bool = False) -> bool:
    """Take the exclusive lock without waiting. True where file locks do not exist (nothing to coordinate with)."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not a POSIX system
        return True
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except OSError:
        return False
    return True


def clock_holder(db_path: str | Path) -> int | None:
    """The pid of the daemon that is the reminder clock of this database right now, or None. Never creates a file."""
    try:
        fh = _lock_path(Path(db_path)).open("r+")
    except OSError:
        return None
    with fh:
        if _flock(fh):  # nobody holds it (released again as the file closes)
            return None
        try:
            return int(fh.read().strip() or 0) or None
        except (OSError, ValueError):
            return None


def _become_clock(db_path: Path, daemon: Daemon, deadline: float | None, poll: float) -> IO[str] | None:
    """One reminder clock per database. Jarvis can start `momentum daemon` in more than one way (jarvis.service, the
    console, the old momentum.service); a second daemon on the same database must not also tick. It stands by instead
    of exiting, so whoever started it sees it running and does not restart it in a loop, and it takes over within a few
    seconds if the first one stops. The lock is the kernel's (flock): it is gone the moment its holder dies, however it
    died. Returns the open lock file (keep it open while ticking), or None when asked to stop while standing by."""
    path = _lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fh = os.fdopen(fd, "r+")
    told = False
    while not _flock(fh):
        if not told:
            told = True
            msg = (
                f"another reminder daemon is already the clock of {db_path}; standing by "
                "(it sends nothing, and takes over if that one stops)"
            )
            log.warning(msg)
            print(f"momentum daemon: {msg}", file=sys.stderr, flush=True)
        left = None if deadline is None else deadline - time.monotonic()
        if (left is not None and left <= 0) or daemon._stop.wait(poll if left is None else min(poll, left)):
            fh.close()
            return None
    with contextlib.suppress(OSError):
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    if told:
        log.warning("the other reminder daemon stopped; this one is the clock now")
    return fh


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
        backups = self.db_path.parent / "backups"
        startup.check_database(self.db_path, backups=backups)
        try:
            conn = dbc.connect(self.db_path)
            try:
                migrate.assert_schema_supported(conn)
                migrate.migrate(conn, backups_dir=backups, now=self.clock.now_utc())
                context.unify_quiet_hours(conn, self.settings, now=self.clock.now_utc())
            except BaseException:
                conn.close()
                raise
        except sqlite3.DatabaseError as exc:
            raise startup.explain_open_error(exc, self.db_path, backups=backups) from exc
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
    db_path = args.db or paths.db_path()
    try:  # before anything (the notifier's action listener included) opens the file
        startup.check_database(db_path, backups=db_path.parent / "backups")
    except startup.StartupError as exc:
        print(f"momentum daemon: {exc}", file=sys.stderr)
        return 1
    notifiers: list[Notifier] = [CaptureNotifier(args.capture)] if args.capture else default_notifiers()
    daemon = Daemon(db_path, notifiers=notifiers, settings=settings, interval=args.tick_seconds)
    listener: ActionListener | None = None
    previous = install_signal_handlers(daemon) if threading.current_thread() is threading.main_thread() else {}
    held: IO[str] | None = None
    try:
        deadline = None if args.max_seconds is None else time.monotonic() + args.max_seconds
        held = _become_clock(db_path, daemon, deadline, min(STANDBY_POLL_SECONDS, max(0.05, args.tick_seconds)))
        if held is None:  # stopped, or a bounded run ran out, while another daemon was the clock
            return 0
        for notifier in notifiers:  # only the clock listens for the notification buttons
            if isinstance(notifier, DbusNotifier):
                listener = ActionListener(db_path, daemon.clock, notifier.instance_for, link_lookup=notifier.link_for)
                listener.start()
                break
        return daemon.run(max_ticks=args.max_ticks, max_seconds=args.max_seconds)
    except migrate.SchemaTooNewError as exc:
        print(f"momentum daemon: refusing to start: {exc}", file=sys.stderr)
        return EXIT_SCHEMA_TOO_NEW
    except startup.StartupError as exc:
        print(f"momentum daemon: {exc}", file=sys.stderr)
        return 1
    finally:
        if held is not None:
            held.close()  # releases the lock
        if listener is not None:
            listener.stop()
        restore_signal_handlers(previous)


if __name__ == "__main__":
    sys.exit(main())
