"""XDG base directory helpers, parametrised by app name. Environment is read on every call so tests can redirect it."""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["AppPaths"]


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


class AppPaths:
    """The per-app config, data and runtime locations. `app` is the directory name used under each XDG root."""

    def __init__(self, app: str) -> None:
        if not app or "/" in app or app in {".", ".."}:
            raise ValueError(f"invalid app name: {app!r}")
        self.app = app

    def config_dir(self) -> Path:
        return _xdg("XDG_CONFIG_HOME", ".config") / self.app

    def data_dir(self) -> Path:
        return _xdg("XDG_DATA_HOME", ".local/share") / self.app

    def runtime_dir(self) -> Path:
        """Per-user runtime dir (audio scratch files, locks). Falls back to a private tmp path."""
        value = os.environ.get("XDG_RUNTIME_DIR")
        base = (
            Path(value)
            if value and os.path.isabs(value)
            else Path(f"/tmp/{self.app}-{os.getuid()}")  # noqa: S108
        )
        return base / self.app

    def config_file(self) -> Path:
        return self.config_dir() / "config.toml"

    def llm_env_file(self) -> Path:
        return self.config_dir() / "llm.env"

    def db_path(self) -> Path:
        return self.data_dir() / "app.db"

    def backups_dir(self) -> Path:
        return self.data_dir() / "backups"
