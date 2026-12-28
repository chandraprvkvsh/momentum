#!/usr/bin/env bash
# Run pytest from the project venv, one test run at a time; set RUNNER to wrap it (for example RUNNER="nice -n 19").
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
VENV="${VIRTUAL_ENV:-$ROOT/.venv}/bin"
if [ -z "${RUNNER+x}" ]; then
  RUNNER=""
fi
LOCK="${XDG_RUNTIME_DIR:-/tmp}/momentum-tests.lock"
if command -v flock >/dev/null 2>&1; then
  exec flock "$LOCK" $RUNNER "$VENV/python" -m pytest "$@"
fi
exec $RUNNER "$VENV/python" -m pytest "$@"
