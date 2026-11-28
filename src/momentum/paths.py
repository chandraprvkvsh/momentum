"""XDG base directory helpers. Environment is read on every call so tests can redirect it."""

from __future__ import annotations

import os
from pathlib import Path

APP = "momentum"


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / APP


def data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / APP


def runtime_dir() -> Path:
    """Per-user runtime dir (audio scratch files, locks). Falls back to a private tmp path."""
    value = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(value) if value and os.path.isabs(value) else Path(f"/tmp/{APP}-{os.getuid()}")  # noqa: S108
    return base / APP


def config_file() -> Path:
    return config_dir() / "config.toml"


def llm_env_file() -> Path:
    return config_dir() / "llm.env"


def db_path() -> Path:
    return data_dir() / "app.db"


def backups_dir() -> Path:
    return data_dir() / "backups"
