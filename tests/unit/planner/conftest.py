from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection as dbc
from momentum.db import migrate


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = dbc.connect(tmp_path / "app.db")
    migrate.migrate(c, backups_dir=tmp_path / "bk", now=datetime(2027, 1, 1, tzinfo=UTC))
    yield c
    c.close()
