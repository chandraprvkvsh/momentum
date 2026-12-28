"""Checks made before the app or the daemon opens its database, so a bad file or folder ends in one clear line.

Nothing here writes to the database file, and nothing replaces it: an empty or damaged file is left exactly as it is
and the person is told what to do. (An empty file is not silently turned into a fresh database: that would hide a
restore that went wrong or a disk that lost data.)
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

__all__ = ["StartupError", "check_database", "explain_open_error"]

_HEADER = b"SQLite format 3\x00"
_DAMAGE_SIGNS = ("malformed", "not a database", "file is encrypted", "unsupported file format")


class StartupError(Exception):
    """The app cannot start. The message is one plain line: what is wrong and what to do about it."""


def check_database(path: Path, *, backups: Path | None = None) -> None:
    """Raise StartupError for a folder or file the app cannot safely use. A missing database is fine (it is created)."""
    folder = path.parent
    hint_backup = f"restore a backup from {backups}" if backups is not None else "restore a backup"
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise StartupError(
            f"Cannot create the data folder {folder} ({exc.strerror or exc}). "
            "Make its parent writable, or set XDG_DATA_HOME to a folder you own."
        ) from exc
    if not os.access(folder, os.W_OK | os.X_OK):
        raise StartupError(
            f"Cannot write to the data folder {folder}. Fix its permissions (for example chmod u+rwx), "
            "or set XDG_DATA_HOME to a folder you own."
        )
    if not path.exists():
        return
    if not path.is_file():
        raise StartupError(f"{path} is not a file. Move it aside and start again.")
    if not os.access(path, os.R_OK):
        raise StartupError(f"Cannot read the database {path}. Fix its permissions (for example chmod u+rw).")
    if not os.access(path, os.W_OK):
        raise StartupError(f"The database {path} is read-only. Fix its permissions (for example chmod u+rw).")
    if path.stat().st_size == 0:
        raise StartupError(
            f"The database file {path} is empty (0 bytes), so it was left alone and nothing was started. "
            "If it is left over from a failed start, delete it and start again; "
            f"if you expect your data, {hint_backup}."
        )
    with path.open("rb") as handle:
        head = handle.read(len(_HEADER))
    if head != _HEADER:
        raise StartupError(
            f"The file {path} is not a valid database, so it was left untouched. "
            f"To keep your data, {hint_backup}; otherwise move it aside and start again."
        )


def explain_open_error(exc: sqlite3.DatabaseError, path: Path, *, backups: Path | None = None) -> StartupError:
    """One line for a database that has a valid header but cannot be opened or migrated."""
    hint_backup = f"restore a backup from {backups}" if backups is not None else "restore a backup"
    text = str(exc).lower()
    if "locked" in text or "busy" in text:
        return StartupError(f"The database {path} is in use by another program. Close it and start again.")
    if "readonly" in text or "read-only" in text:
        return StartupError(f"The database {path} is read-only. Fix its permissions (for example chmod u+rw).")
    detail = " ".join(str(exc).split())[:80]
    if "disk is full" in text:
        return StartupError(f"The disk holding {path} is full. Free some space and start again.")
    if "disk i/o" in text or "unable to open" in text:
        return StartupError(f"Cannot read or write the database {path} ({detail}). Check the disk and permissions.")
    if any(sign in text for sign in _DAMAGE_SIGNS):
        return StartupError(
            f"The database {path} is damaged ({detail}), so it was left untouched. "
            f"To keep your data, {hint_backup} (see Restore from a backup in the README)."
        )
    return StartupError(
        f"Could not open or upgrade the database {path} ({detail}). This does not mean it is damaged: "
        "keep the file, and report this message."
    )
