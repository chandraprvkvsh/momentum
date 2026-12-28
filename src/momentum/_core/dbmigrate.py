"""Forward-only SQL migrations tracked with `PRAGMA user_version` (shared by the apps).

Migration files are `NNNN_name.sql` in `db/migrations/`, numbered from 1 without gaps. Each is
applied in its own `BEGIN IMMEDIATE` transaction together with the user_version bump. Before any
pending migration touches an existing (non-empty) database, a copy is made with the sqlite3
backup API: `backups/app-<version>-<UTC timestamp>.db` (mode 0600, directory 0700). There are no down
migrations. A database whose `user_version` is newer than the newest packaged migration is refused
(`SchemaTooNewError`) before anything is read, written or backed up; restoring means copying a backup back.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

__all__ = [
    "Migration",
    "MigrationError",
    "MigrationResult",
    "SchemaTooNewError",
    "assert_schema_supported",
    "current_version",
    "discover",
    "latest_version",
    "migrate",
    "split_statements",
]

_NAME = re.compile(r"(\d{4})_[A-Za-z0-9_]+\.sql")


class MigrationError(RuntimeError):
    """A migration is malformed or failed (the database is left at its previous version)."""


class SchemaTooNewError(MigrationError):
    """The database was migrated by newer code; this code must not touch it."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str


@dataclass(frozen=True, slots=True)
class MigrationResult:
    applied: tuple[int, ...]
    backup: Path | None


def discover(directory: Path | None = None, *, package: str | None = None) -> list[Migration]:
    """Migrations in version order. Uses the packaged ones (`<package>/migrations`, e.g. `vitalis.db`)
    unless `directory` is given. One of the two is required."""
    if directory is None:
        if package is None:
            raise ValueError("discover() needs a migrations directory or the name of the package that holds them")
        entries = [
            (e.name, e.read_text(encoding="utf-8"))
            for e in resources.files(package).joinpath("migrations").iterdir()
            if e.is_file()
        ]
    else:
        entries = [(e.name, e.read_text(encoding="utf-8")) for e in directory.iterdir() if e.is_file()]
    found: list[Migration] = []
    for name, sql in entries:
        match = _NAME.fullmatch(name)
        if match is not None:
            found.append(Migration(int(match.group(1)), name, sql))
    found.sort(key=lambda m: m.version)
    seen: set[int] = set()
    for expected, mig in enumerate(found, start=1):
        if mig.version in seen:
            raise MigrationError(f"duplicate migration number {mig.version:04d}")
        seen.add(mig.version)
        if mig.version != expected:
            raise MigrationError(f"migration gap: expected {expected:04d}, found {mig.name}")
    return found


def latest_version(directory: Path | None = None, *, package: str | None = None) -> int:
    found = discover(directory, package=package)
    return found[-1].version if found else 0


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def assert_schema_supported(
    conn: sqlite3.Connection, directory: Path | None = None, *, package: str | None = None
) -> None:
    """Startup check for both processes: refuse a database newer than this code."""
    have, known = current_version(conn), latest_version(directory, package=package)
    if have > known:
        raise SchemaTooNewError(f"database schema version {have} is newer than this code supports ({known})")


def split_statements(sql: str) -> list[str]:
    """Split a script into statements, keeping CREATE TRIGGER bodies whole."""
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    return statements


def _has_content(conn: sqlite3.Connection) -> bool:
    count = int(conn.execute("SELECT count(*) FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone()[0])
    return count > 0


def _backup(conn: sqlite3.Connection, backups_dir: Path, now: datetime) -> Path:
    """Copy under a temporary name, then rename: a killed run never leaves a file that looks like a backup. The name
    carries the version read from the copy itself, because another process may migrate while this one starts."""
    backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    fd, name = tempfile.mkstemp(prefix=".app-", suffix=".partial", dir=backups_dir)  # 0600
    os.close(fd)
    partial = Path(name)
    try:
        dest = sqlite3.connect(partial)
        try:
            conn.backup(dest)
            version = current_version(dest)
        finally:
            dest.close()
        fd = os.open(partial, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        target = backups_dir / f"app-{version}-{stamp}.db"
        counter = 1
        while target.exists():
            target = backups_dir / f"app-{version}-{stamp}-{counter}.db"
            counter += 1
        os.replace(partial, target)
        return target
    finally:
        partial.unlink(missing_ok=True)


def migrate(
    conn: sqlite3.Connection,
    *,
    backups_dir: Path,
    now: datetime | None = None,
    migrations_dir: Path | None = None,
    package: str | None = None,
) -> MigrationResult:
    """Apply every pending migration in order. Returns what was applied and the backup path, if any."""
    migrations = discover(migrations_dir, package=package)
    assert_schema_supported(conn, migrations_dir, package=package)
    start = current_version(conn)
    pending = [m for m in migrations if m.version > start]
    if not pending:
        return MigrationResult(applied=(), backup=None)
    backup: Path | None = None
    if _has_content(conn):
        backup = _backup(conn, backups_dir, now or datetime.now(UTC))
    applied: list[int] = []
    for mig in pending:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if current_version(conn) >= mig.version:  # another process got here first
                conn.execute("ROLLBACK")
                continue
            for statement in split_statements(mig.sql):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={int(mig.version)}")
            conn.execute("COMMIT")
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MigrationError(f"migration {mig.name} failed: {exc}") from exc
        applied.append(mig.version)
    return MigrationResult(applied=tuple(applied), backup=backup)
