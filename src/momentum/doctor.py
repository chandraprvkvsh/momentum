"""`momentum doctor`. The implementation moved to the shared core (`_core`) (momentum._core.doctor); this module injects the app's
version, paths and config and keeps the original names (`probe_llm`, `api_root`, `httpx`, ...) importable."""

from __future__ import annotations

from typing import TextIO

import httpx  # noqa: F401  (tests patch `momentum.doctor.httpx.Client`)
from momentum._core.doctor import (
    REASONING_VALUES,
    DoctorApp,
    LLMReport,
    api_root,
    format_table,
    probe_llm,
)
from momentum._core.doctor import run_doctor as _run_doctor

from momentum import __version__, paths
from momentum.config import ConfigError, load_llm_settings

__all__ = ["REASONING_VALUES", "LLMReport", "api_root", "format_table", "probe_llm", "run_doctor"]

_APP = DoctorApp(
    name="Momentum",
    version=__version__,
    config_dir=paths.config_dir,
    data_dir=paths.data_dir,
    load_llm_settings=load_llm_settings,
    config_error=ConfigError,
)


def run_doctor(
    *,
    llm: bool,
    base_url: str | None,
    gap_s: float = 1.0,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    return _run_doctor(_APP, llm=llm, base_url=base_url, gap_s=gap_s, out=out, err=err, probe=probe_llm)
