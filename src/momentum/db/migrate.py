"""Forward-only SQL migrations tracked with `PRAGMA user_version` (PLAN section 3.4).

Migration files are `NNNN_name.sql` in `db/migrations/`, numbered from 1 without gaps. Each is
applied in its own `BEGIN IMMEDIATE` transaction together with the user_version bump. Before any
pending migration touches an existing (non-empty) database, a copy is made with the sqlite3
backup API: `backups/app-<version>-<UTC timestamp>.db`. There are no down migrations; restoring
means copying a backup back.
"""

from __future__ import annotations

import os
import re
import sqlite3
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


def discover(directory: Path | None = None) -> list[Migration]:
    """Migrations in version order. Uses the packaged ones unless `directory` is given."""
    if directory is None:
        entries = [
            (e.name, e.read_text(encoding="utf-8"))
            for e in resources.files("momentum.db").joinpath("migrations").iterdir()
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


def latest_version(directory: Path | None = None) -> int:
    found = discover(directory)
    return found[-1].version if found else 0


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def assert_schema_supported(conn: sqlite3.Connection, directory: Path | None = None) -> None:
    """Startup check for both processes: refuse a database newer than this code."""
    have, known = current_version(conn), latest_version(directory)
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


def _backup(conn: sqlite3.Connection, backups_dir: Path, version: int, now: datetime) -> Path:
    backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backups_dir / f"app-{version}-{stamp}.db"
    counter = 1
    while target.exists():
        target = backups_dir / f"app-{version}-{stamp}-{counter}.db"
        counter += 1
    fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    os.close(fd)
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    return target


def migrate(
    conn: sqlite3.Connection,
    *,
    backups_dir: Path,
    now: datetime | None = None,
    migrations_dir: Path | None = None,
) -> MigrationResult:
    """Apply every pending migration in order. Returns what was applied and the backup path, if any."""
    migrations = discover(migrations_dir)
    assert_schema_supported(conn, migrations_dir)
    start = current_version(conn)
    pending = [m for m in migrations if m.version > start]
    if not pending:
        return MigrationResult(applied=(), backup=None)
    backup: Path | None = None
    if _has_content(conn):
        backup = _backup(conn, backups_dir, start, now or datetime.now(UTC))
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
