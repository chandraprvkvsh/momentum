import io
import logging
import os
from pathlib import Path

import pytest

from momentum import paths
from momentum.config import ConfigError, load_llm_settings, load_settings, redact
from momentum.logging_setup import setup_logging

SECRET = "sk-" + "TESTKEY" * 6  # synthetic, assembled at runtime so the scanner never sees a literal


def _env_file(tmp_path: Path, mode: int, body: str | None = None) -> Path:
    path = tmp_path / "llm.env"
    path.write_text(body or f"LLM_BASE_URL=https://llm.example.test/v1\nLLM_API_KEY={SECRET}\nLLM_MODEL=m1\n")
    path.chmod(mode)
    return path


def test_refuses_env_file_with_loose_mode(tmp_path: Path) -> None:
    path = _env_file(tmp_path, 0o644)
    with pytest.raises(ConfigError) as info:
        load_llm_settings(env={}, env_file=path)
    assert "0600" in str(info.value)
    assert SECRET not in str(info.value)
    assert SECRET not in repr(info.value)


def test_refuses_group_readable_and_symlink(tmp_path: Path) -> None:
    path = _env_file(tmp_path, 0o640)
    with pytest.raises(ConfigError):
        load_llm_settings(env={}, env_file=path)
    good = _env_file(tmp_path, 0o600)
    link = tmp_path / "link.env"
    link.symlink_to(good)
    with pytest.raises(ConfigError):
        load_llm_settings(env={}, env_file=link)


def test_loads_env_file_with_mode_0600(tmp_path: Path) -> None:
    path = _env_file(tmp_path, 0o600)
    settings = load_llm_settings(env={}, env_file=path)
    assert settings.base_url == "https://llm.example.test/v1"
    assert settings.api_key == SECRET
    assert settings.model == "m1"


def test_environment_wins_over_file_and_missing_file_is_fine(tmp_path: Path) -> None:
    path = _env_file(tmp_path, 0o600)
    settings = load_llm_settings(env={"LLM_MODEL": "from-env"}, env_file=path)
    assert settings.model == "from-env"
    empty = load_llm_settings(env={}, env_file=tmp_path / "absent.env")
    assert empty.base_url is None and empty.api_key is None and empty.model is None


def test_key_never_in_repr_or_str_of_settings(tmp_path: Path) -> None:
    settings = load_llm_settings(env={"LLM_API_KEY": SECRET})
    assert SECRET not in repr(settings)
    assert SECRET not in str(settings)


def test_malformed_env_file_error_has_no_content(tmp_path: Path) -> None:
    path = _env_file(tmp_path, 0o600, body=f"this is not an assignment {SECRET}\n")
    with pytest.raises(ConfigError) as info:
        load_llm_settings(env={}, env_file=path)
    assert SECRET not in str(info.value)


def test_key_never_appears_in_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    stream = io.StringIO()
    setup_logging(level=logging.DEBUG, stream=stream, secrets=[SECRET])
    log = logging.getLogger("momentum.test")
    with caplog.at_level(logging.DEBUG):
        load_llm_settings(env={"LLM_API_KEY": SECRET})
    assert SECRET not in caplog.text  # loading the settings logs nothing sensitive
    log.info("calling with key %s", SECRET)
    log.error(f"fstring key {SECRET}")
    assert SECRET not in stream.getvalue()
    assert "***" in stream.getvalue()


def test_redact_removes_secret_from_exception_text() -> None:
    err = RuntimeError(f"401 for header Authorization: Bearer {SECRET}")
    cleaned = redact(str(err), [SECRET])
    assert SECRET not in cleaned
    assert redact("nothing here", [SECRET, ""]) == "nothing here"
    assert redact("abc", []) == "abc"


def test_defaults_without_config_file(tmp_path: Path) -> None:
    s = load_settings(tmp_path / "none.toml")
    assert s.nudge_budget == 6
    assert (s.quiet_start, s.quiet_end) == ("21:30", "08:00")
    assert s.load_cap_min == 300
    assert s.buffer_default == 1.3


def test_config_toml_overrides_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[nudges]\nbudget = 3\nquiet_start = "22:00"\n[planner]\nload_cap_min = 240\nbuffer_default = 1.5\n'
    )
    s = load_settings(path)
    got = (s.nudge_budget, s.quiet_start, s.quiet_end, s.load_cap_min, s.buffer_default)
    assert got == (3, "22:00", "08:00", 240, 1.5)
    path.write_text('[nudges]\nquiet_start = "25:99"\n')
    with pytest.raises(ConfigError):
        load_settings(path)
    path.write_text("[planner]\nbuffer_default = 9\n")
    with pytest.raises(ConfigError):
        load_settings(path)
    path.write_text("not = [valid toml")
    with pytest.raises(ConfigError):
        load_settings(path)


def test_xdg_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert paths.config_dir() == tmp_path / "xdg-config" / "momentum"
    assert paths.data_dir() == tmp_path / "xdg-data" / "momentum"
    assert paths.db_path().name == "app.db"
    assert paths.llm_env_file().name == "llm.env"
    assert paths.config_file().name == "config.toml"
    assert paths.backups_dir().parent == paths.data_dir()
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert paths.config_dir() == tmp_path / "home" / ".config" / "momentum"
    assert os.fspath(paths.config_dir())
