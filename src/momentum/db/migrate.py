"""Forward-only SQL migrations (`PRAGMA user_version`). The implementation moved to the shared core (`_core`) (momentum._core.dbmigrate);
this module binds it to this app's packaged migrations and keeps every import path working."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from momentum._core import dbmigrate as _core
from momentum._core.dbmigrate import (
    Migration,
    MigrationError,
    MigrationResult,
    SchemaTooNewError,
    current_version,
    split_statements,
)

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

PACKAGE = "momentum.db"


def discover(directory: Path | None = None) -> list[Migration]:
    return _core.discover(directory, package=PACKAGE)


def latest_version(directory: Path | None = None) -> int:
    return _core.latest_version(directory, package=PACKAGE)


def assert_schema_supported(conn: sqlite3.Connection, directory: Path | None = None) -> None:
    _core.assert_schema_supported(conn, directory, package=PACKAGE)


def migrate(
    conn: sqlite3.Connection,
    *,
    backups_dir: Path,
    now: datetime | None = None,
    migrations_dir: Path | None = None,
) -> MigrationResult:
    return _core.migrate(conn, backups_dir=backups_dir, now=now, migrations_dir=migrations_dir, package=PACKAGE)
