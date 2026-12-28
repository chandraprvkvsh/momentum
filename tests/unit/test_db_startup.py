"""D5: a corrupt or empty database, or a data folder that cannot be written, stops the app with one
clear line saying what to do (never a traceback), leaves the original file untouched and never swaps in a fresh database
without saying so."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from momentum import cli
from momentum.db import connection, migrate, startup
from momentum.web.app import create_app


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def folder_listing(path: Path) -> list[str]:
    return sorted(p.name for p in path.iterdir())


@pytest.fixture
def data(tmp_path: Path) -> Path:
    return tmp_path / "xdg-data" / "momentum"


def test_a_zero_byte_database_is_refused_and_not_replaced(data: Path) -> None:
    data.mkdir(parents=True)
    db = data / "app.db"
    db.touch()
    with pytest.raises(startup.StartupError) as err:
        create_app(db_path=db, backups_dir=data / "backups")
    message = str(err.value)
    assert "\n" not in message and "empty (0 bytes)" in message and "left alone" in message
    assert "delete it" in message and "backup" in message
    assert db.stat().st_size == 0 and folder_listing(data) == ["app.db"], "no fresh database, no -wal, no backup"


def test_a_garbage_database_is_refused_and_byte_identical_afterwards(data: Path) -> None:
    data.mkdir(parents=True)
    db = data / "app.db"
    db.write_bytes(b"this is not a database " * 200)
    before = digest(db)
    with pytest.raises(startup.StartupError) as err:
        create_app(db_path=db, backups_dir=data / "backups")
    message = str(err.value)
    assert "\n" not in message and "not a valid database" in message and str(db) in message
    assert "restore" in message and "move it aside" in message
    assert digest(db) == before and folder_listing(data) == ["app.db"]


def test_a_database_damaged_in_the_middle_is_refused_with_one_line(data: Path) -> None:
    db = data / "app.db"
    conn = connection.connect(db)
    migrate.migrate(conn, backups_dir=data / "backups")
    conn.close()
    raw = bytearray(db.read_bytes())
    for offset in range(100, 140):  # the header stays valid; the schema page is destroyed
        raw[offset] = 0xFF
    raw[4096 : 4096 + 600] = b"\xff" * 600
    db.write_bytes(bytes(raw))
    for suffix in ("-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    before = digest(db)
    with pytest.raises(startup.StartupError) as err:
        create_app(db_path=db, backups_dir=data / "backups")
    assert "\n" not in str(err.value) and "damaged" in str(err.value)
    assert digest(db) == before


def test_a_data_folder_that_cannot_be_written_is_one_clear_line(tmp_path: Path) -> None:
    locked = tmp_path / "ro"
    locked.mkdir()
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as a user that ignores directory permissions")
        with pytest.raises(startup.StartupError) as err:
            create_app(db_path=locked / "momentum" / "app.db", backups_dir=locked / "b")
        message = str(err.value)
        assert "\n" not in message and "cannot create the data folder" in message.lower() and "XDG_DATA_HOME" in message
        assert folder_listing(locked) == []
    finally:
        locked.chmod(stat.S_IRWXU)


def test_a_read_only_database_file_is_one_clear_line(data: Path) -> None:
    db = data / "app.db"
    conn = connection.connect(db)
    migrate.migrate(conn, backups_dir=data / "backups")
    conn.close()
    db.chmod(stat.S_IRUSR)
    try:
        if os.access(db, os.W_OK):
            pytest.skip("running as a user that ignores file permissions")
        with pytest.raises(startup.StartupError) as err:
            startup.check_database(db, backups=data / "backups")
        assert "\n" not in str(err.value) and "read-only" in str(err.value)
    finally:
        db.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_the_command_prints_one_line_and_exits_1_never_a_traceback(
    data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data.mkdir(parents=True)
    (data / "app.db").write_bytes(b"garbage" * 100)
    code = cli.main(["serve", "--port", "29587"])
    captured = capsys.readouterr()
    assert code == 1 and captured.out == ""
    assert captured.err.count("\n") == 1 and captured.err.startswith("momentum: ")
    assert "Traceback" not in captured.err


def test_a_healthy_database_passes_and_a_missing_one_is_created_as_before(data: Path) -> None:
    startup.check_database(data / "app.db", backups=data / "backups")  # nothing there yet: fine, created on connect
    app = create_app(db_path=data / "app.db", backups_dir=data / "backups")
    assert app is not None and (data / "app.db").stat().st_size > 0
    startup.check_database(data / "app.db", backups=data / "backups")


def test_an_existing_data_folder_without_write_permission_is_one_clear_line(tmp_path: Path) -> None:
    folder = tmp_path / "existing"
    folder.mkdir(mode=0o700)
    folder.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(folder, os.W_OK):
            pytest.skip("running as a user that ignores directory permissions")
        with pytest.raises(startup.StartupError) as err:
            create_app(db_path=folder / "app.db", backups_dir=tmp_path / "b")
        assert "\n" not in str(err.value) and "cannot write to the data folder" in str(err.value).lower()
        assert folder_listing(folder) == []
    finally:
        folder.chmod(stat.S_IRWXU)


def test_the_daemon_also_refuses_a_bad_database_with_one_line(data: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from momentum.daemon import loop

    data.mkdir(parents=True)
    db = data / "app.db"
    db.touch()
    code = loop.main(["--db", str(db), "--max-ticks", "1"])
    err = capsys.readouterr().err
    assert code == 1 and err.count("\n") == 1 and "empty (0 bytes)" in err and "Traceback" not in err
    assert db.stat().st_size == 0 and folder_listing(data) == ["app.db"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("database disk image is malformed", "damaged"),
        ("file is not a database", "damaged"),
        ("database is locked", "in use"),
        ("database or disk is full", "full"),
        ("disk I/O error", "Cannot read or write"),
        ("no such column: title", "does not mean it is damaged"),
    ],
)
def test_only_corruption_is_called_damaged(tmp_path: Path, error: str, expected: str) -> None:
    message = str(startup.explain_open_error(sqlite3.OperationalError(error), tmp_path / "app.db"))
    assert expected in message and "\n" not in message
    assert ("is damaged (" in message) is (expected == "damaged")
