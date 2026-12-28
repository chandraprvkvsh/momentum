"""XDG base directory helpers for this app. The logic lives in the shared core (`_core`) (momentum._core.paths); only the name is here."""

from __future__ import annotations

from momentum._core.paths import AppPaths

APP = "momentum"

_paths = AppPaths(APP)

config_dir = _paths.config_dir
data_dir = _paths.data_dir
runtime_dir = _paths.runtime_dir
config_file = _paths.config_file
llm_env_file = _paths.llm_env_file
db_path = _paths.db_path
backups_dir = _paths.backups_dir
