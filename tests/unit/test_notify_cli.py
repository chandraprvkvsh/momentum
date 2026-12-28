"""`momentum notify install | uninstall | status [--dry-run]`: a systemd USER unit; nothing runs for real here."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from momentum import cli, notify_cli

EXEC = "/opt/momentum/bin/momentum daemon"


class FakeSystemctl:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.calls: list[list[str]] = []
        self.returncode, self.stdout = returncode, stdout

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), self.returncode, self.stdout, "")


def test_unit_is_the_packaged_one_with_a_full_path() -> None:
    unit = notify_cli.render_unit(EXEC)
    assert f"ExecStart={EXEC}\n" in unit and "env momentum" not in unit
    assert "[Install]" in unit and "WantedBy=default.target" in unit and "NoNewPrivileges=yes" in unit
    packaged = Path(notify_cli.__file__).parent / "packaging" / notify_cli.UNIT_NAME
    assert "momentum notify install" in packaged.read_text(encoding="utf-8")


def test_install_writes_the_unit_and_enables_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ctl = FakeSystemctl()
    assert notify_cli.install(dry_run=False, runner=ctl, target_dir=tmp_path, exec_start=EXEC) == 0
    assert (tmp_path / "momentum.service").read_text(encoding="utf-8") == notify_cli.render_unit(EXEC)
    assert ctl.calls == [["daemon-reload"], ["enable", "--now", "momentum.service"]]
    out = capsys.readouterr().out
    assert "Writing" in out and "systemctl --user enable --now momentum.service" in out


def test_install_twice_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ctl = FakeSystemctl()
    notify_cli.install(dry_run=False, runner=ctl, target_dir=tmp_path, exec_start=EXEC)
    first = (tmp_path / "momentum.service").read_text(encoding="utf-8")
    capsys.readouterr()
    assert notify_cli.install(dry_run=False, runner=ctl, target_dir=tmp_path, exec_start=EXEC) == 0
    assert (tmp_path / "momentum.service").read_text(encoding="utf-8") == first
    assert "already up to date" in capsys.readouterr().out


def test_dry_run_prints_the_steps_and_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ctl = FakeSystemctl()
    assert notify_cli.install(dry_run=True, runner=ctl, target_dir=tmp_path / "u", exec_start=EXEC) == 0
    assert not (tmp_path / "u").exists() and ctl.calls == []
    out = capsys.readouterr().out
    assert (
        "[dry run] would write" in out and "[dry run] would run: systemctl --user enable --now momentum.service" in out
    )
    assert "Nothing was changed" in out
    notify_cli.install(dry_run=False, runner=ctl, target_dir=tmp_path, exec_start=EXEC)
    ctl.calls.clear()
    assert notify_cli.uninstall(dry_run=True, runner=ctl, target_dir=tmp_path) == 0
    assert (tmp_path / "momentum.service").exists() and ctl.calls == []


def test_uninstall_disables_and_removes_and_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ctl = FakeSystemctl()
    assert notify_cli.uninstall(dry_run=False, runner=ctl, target_dir=tmp_path) == 0
    assert "not installed" in capsys.readouterr().out and ctl.calls == []
    notify_cli.install(dry_run=False, runner=ctl, target_dir=tmp_path, exec_start=EXEC)
    ctl.calls.clear()
    assert notify_cli.uninstall(dry_run=False, runner=ctl, target_dir=tmp_path) == 0
    assert not (tmp_path / "momentum.service").exists()
    assert ctl.calls[0] == ["disable", "--now", "momentum.service"]


def test_a_failing_systemctl_is_reported_not_raised(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert notify_cli.install(dry_run=False, runner=FakeSystemctl(1), target_dir=tmp_path, exec_start=EXEC) == 1
    assert "systemctl failed" in capsys.readouterr().out

    def missing(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("systemctl")

    assert notify_cli.install(dry_run=False, runner=missing, target_dir=tmp_path, exec_start=EXEC) == 1
    assert notify_cli.status(runner=missing, target_dir=tmp_path) == 0


def test_status_reports_the_unit_and_systemctl_answers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert notify_cli.status(runner=FakeSystemctl(0, "enabled\n"), target_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "not installed" in out and "Enabled: enabled" in out and "Running: enabled" in out


def test_unit_dir_follows_xdg_config_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert notify_cli.unit_dir() == tmp_path / "systemd" / "user"


def test_the_command_line_wires_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cli.main(["notify", "install", "--dry-run"]) == 0
    assert "[dry run]" in capsys.readouterr().out and not (tmp_path / "systemd").exists()
    assert cli.main(["notify", "uninstall", "--dry-run"]) == 0
    with pytest.raises(SystemExit):
        cli.main(["notify"])
