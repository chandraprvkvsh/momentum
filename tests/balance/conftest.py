"""Fixtures for the balance tests: a migrated temporary database. Nothing touches real data directories."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection, migrate

T0 = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)  # a Friday
TZ = "Europe/London"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connection.connect(tmp_path / "xdg-data" / "momentum" / "app.db")
    migrate.migrate(conn, backups_dir=tmp_path / "backups", now=T0)
    yield conn
    conn.close()
