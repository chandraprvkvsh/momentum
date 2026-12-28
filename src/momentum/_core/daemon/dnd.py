"""Do Not Disturb awareness for GNOME. The result is recorded, never used to suppress sending."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

__all__ = ["GSETTINGS_ARGV", "dnd_active"]

GSETTINGS_ARGV = ["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"]


def _run(argv: list[str]) -> Any:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv, capture_output=True, text=True, timeout=3, check=False
    )


def dnd_active(runner: Callable[[list[str]], Any] = _run) -> bool | None:
    """True when banners are off (Do Not Disturb), False when they are on, None when unknown.

    `gsettings get ... show-banners` prints `true` while banners are shown.
    """
    try:
        done = runner(list(GSETTINGS_ARGV))
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    value = str(done.stdout).strip().lower()
    if value == "true":
        return False
    if value == "false":
        return True
    return None
