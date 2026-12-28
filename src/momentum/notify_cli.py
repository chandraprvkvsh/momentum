"""`momentum notify install | uninstall | status [--dry-run]`: manage the reminder daemon as a systemd USER service.

Nothing is enabled unless the person runs `install`. Every step is printed. `--dry-run` prints the same steps and
changes nothing (it neither writes the unit file nor runs systemctl). The commands are idempotent: installing twice
leaves one identical unit file; uninstalling when nothing is installed says so and succeeds.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from importlib import resources
from pathlib import Path

__all__ = ["UNIT_NAME", "Runner", "install", "render_unit", "run", "status", "uninstall", "unit_dir"]

UNIT_NAME = "momentum.service"
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def _systemctl(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argument list, no shell
        ["systemctl", "--user", *argv],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "systemd" / "user"


def render_unit(exec_start: str) -> str:
    """The packaged unit with `ExecStart` set to `exec_start` (the full command line that runs the daemon)."""
    template = resources.files("momentum").joinpath("packaging", UNIT_NAME).read_text(encoding="utf-8")
    lines = []
    for line in template.splitlines():
        if line.startswith("ExecStart="):
            line = f"ExecStart={exec_start}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def _exec_start() -> str:
    """This installation's own command: the `momentum` script on PATH, else the running interpreter."""
    found = shutil.which("momentum")
    if found and " " not in found:
        return f"{Path(found).absolute()} daemon"
    return f"{sys.executable} -m momentum.daemon.loop"


def _say(text: str) -> None:
    print(text)


def install(
    *, dry_run: bool, runner: Runner = _systemctl, target_dir: Path | None = None, exec_start: str | None = None
) -> int:
    directory = target_dir or unit_dir()
    unit = directory / UNIT_NAME
    content = render_unit(exec_start or _exec_start())
    _say(f"Momentum reminder service (systemd user unit): {unit}")
    unchanged = unit.exists() and unit.read_text(encoding="utf-8") == content
    if unchanged:
        _say("The unit file is already up to date.")
    else:
        if dry_run:
            _say(f"[dry run] would write {unit}:\n---\n{content}---")
        else:
            _say(f"Writing {unit}")
            directory.mkdir(parents=True, exist_ok=True)
            unit.write_text(content, encoding="utf-8")
    steps = (["daemon-reload"], ["enable", "--now", UNIT_NAME])
    for argv in steps:
        _say(f"{'[dry run] would run' if dry_run else 'Running'}: systemctl --user {' '.join(argv)}")
        if dry_run:
            continue
        try:
            done = runner(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            _say(f"Could not run systemctl: {exc}")
            return 1
        if done.returncode != 0:
            _say(f"systemctl failed ({done.returncode}): {(done.stderr or done.stdout).strip()[:300]}")
            return 1
    _say("Done." if not dry_run else "[dry run] Nothing was changed.")
    return 0


def uninstall(*, dry_run: bool, runner: Runner = _systemctl, target_dir: Path | None = None) -> int:
    directory = target_dir or unit_dir()
    unit = directory / UNIT_NAME
    _say(f"Momentum reminder service (systemd user unit): {unit}")
    if not unit.exists():
        _say("It is not installed. Nothing to do.")
        return 0
    argv = ["disable", "--now", UNIT_NAME]
    _say(f"{'[dry run] would run' if dry_run else 'Running'}: systemctl --user {' '.join(argv)}")
    if not dry_run:
        try:
            runner(argv)  # a unit that is already stopped is fine; the file is removed either way
        except (OSError, subprocess.SubprocessError) as exc:
            _say(f"Could not run systemctl ({exc}); removing the file anyway.")
    _say(f"{'[dry run] would remove' if dry_run else 'Removing'} {unit}")
    if not dry_run:
        unit.unlink()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            runner(["daemon-reload"])
    _say("Done." if not dry_run else "[dry run] Nothing was changed.")
    return 0


def status(*, runner: Runner = _systemctl, target_dir: Path | None = None) -> int:
    unit = (target_dir or unit_dir()) / UNIT_NAME
    _say(f"Unit file: {unit} ({'present' if unit.exists() else 'not installed'})")
    for label, argv in (("Enabled", ["is-enabled", UNIT_NAME]), ("Running", ["is-active", UNIT_NAME])):
        try:
            done = runner(argv)
            _say(f"{label}: {(done.stdout or done.stderr).strip() or 'unknown'}")
        except (OSError, subprocess.SubprocessError) as exc:
            _say(f"{label}: unknown (systemctl not usable: {exc})")
    _say("Settings and the notification inbox: Settings > Notifications in the web app.")
    return 0


def run(argv: Sequence[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="momentum notify", description="Manage the reminder service (systemd user unit)."
    )
    sub = parser.add_subparsers(dest="action", required=True)
    for name, text in (
        ("install", "write the user unit and enable it now"),
        ("uninstall", "disable the user unit and remove it"),
        ("status", "show whether it is installed and running"),
    ):
        p = sub.add_parser(name, help=text)
        if name != "status":
            p.add_argument("--dry-run", action="store_true", help="print what would happen; change nothing")
    args = parser.parse_args(list(argv))
    if args.action == "install":
        return install(dry_run=args.dry_run)
    if args.action == "uninstall":
        return uninstall(dry_run=args.dry_run)
    return status()
