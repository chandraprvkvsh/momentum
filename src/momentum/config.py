"""Configuration: LLM settings from the environment, non-secret settings from config.toml.

The API key is never logged, printed or placed in exception text.
"""

from __future__ import annotations

import os
import re
import stat
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from momentum import paths

ENV_KEYS = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ConfigError(Exception):
    """A configuration problem. Messages never contain secret values."""


def redact(text: str, secrets: Iterable[str | None]) -> str:
    """Replace every secret occurrence in `text` with ***."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


@dataclass(frozen=True)
class LLMSettings:
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    model: str | None = None

    def __str__(self) -> str:
        key = "<set>" if self.api_key else "<unset>"
        return f"LLMSettings(base_url={self.base_url!r}, api_key={key}, model={self.model!r})"


def _parse_env_file(path: Path) -> dict[str, str]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if stat.S_ISLNK(info.st_mode):
        raise ConfigError(f"{path} is a symlink; refusing to read it (use a regular file with mode 0600)")
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        raise ConfigError(f"{path} has mode {mode:04o}; it must be 0600 (run: chmod 600 {path})")
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ConfigError(f"{path}: line {number} is not KEY=VALUE")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[name] = value
    return values


def load_llm_settings(env: Mapping[str, str] | None = None, env_file: Path | None = None) -> LLMSettings:
    """Read LLM_* settings. The environment wins; the env file fills gaps and must be mode 0600."""
    environ = os.environ if env is None else env
    file_values = _parse_env_file(env_file if env_file is not None else paths.llm_env_file())

    def pick(name: str) -> str | None:
        return environ.get(name) or file_values.get(name) or None

    return LLMSettings(base_url=pick("LLM_BASE_URL"), api_key=pick("LLM_API_KEY"), model=pick("LLM_MODEL"))


@dataclass(frozen=True)
class Settings:
    """Non-secret settings (config.toml)."""

    nudge_budget: int = 6
    quiet_start: str = "21:30"
    quiet_end: str = "08:00"
    load_cap_min: int = 300
    buffer_default: float = 1.3


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"config.toml: [{name}] must be a table")
    return value


def _num(table: dict[str, Any], key: str, default: Any, kind: type, lo: float, hi: float, where: str) -> Any:
    value = table.get(key, default)
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind is int:
        ok = isinstance(value, int) and not isinstance(value, bool)
    if not ok or not lo <= value <= hi:
        raise ConfigError(f"config.toml: {where}.{key} must be a {kind.__name__} between {lo:g} and {hi:g}")
    return kind(value)


def _hhmm(table: dict[str, Any], key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ConfigError(f"config.toml: nudges.{key} must look like HH:MM")
    return value


REGIONS = ("US", "UK", "IE", "EU", "CA", "AU", "IN", "OTHER")


def load_region(path: Path | None = None) -> str:
    """`[profile] region` of config.toml: it picks the crisis helplines. Missing file or key means US."""
    target = path if path is not None else paths.config_file()
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "US"
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{target} is not valid TOML: {exc}") from exc
    value = _section(data, "profile").get("region", "US")
    if value not in REGIONS:
        raise ConfigError(f"config.toml: profile.region must be one of {', '.join(REGIONS)}")
    return str(value)


def load_settings(path: Path | None = None) -> Settings:
    """Load config.toml (missing file means defaults)."""
    target = path if path is not None else paths.config_file()
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return Settings()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{target} is not valid TOML: {exc}") from exc
    nudges, planner = _section(data, "nudges"), _section(data, "planner")
    defaults = Settings()
    return Settings(
        nudge_budget=_num(nudges, "budget", defaults.nudge_budget, int, 0, 100, "nudges"),
        quiet_start=_hhmm(nudges, "quiet_start", defaults.quiet_start),
        quiet_end=_hhmm(nudges, "quiet_end", defaults.quiet_end),
        load_cap_min=_num(planner, "load_cap_min", defaults.load_cap_min, int, 30, 1440, "planner"),
        buffer_default=_num(planner, "buffer_default", defaults.buffer_default, float, 1.0, 2.0, "planner"),
    )
