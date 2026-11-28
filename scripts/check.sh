#!/usr/bin/env bash
# Full local gate: ruff, mypy, secret scan, non-live tests. Stops on the first failure.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# Use the active virtualenv if there is one, otherwise ./.venv. Set RUNNER to wrap heavy commands
# (for example RUNNER="nice -n 19"); by default nothing is wrapped.
VENV="${VIRTUAL_ENV:-$ROOT/.venv}/bin"
if [ -z "${RUNNER+x}" ]; then
  RUNNER=""
fi

echo "== ruff =="
$RUNNER "$VENV/ruff" check .
echo "== mypy =="
$RUNNER "$VENV/mypy"
echo "== secret scan =="
"$VENV/python" scripts/secret_scan.py --root "$ROOT"
echo "== pytest (non-live) =="
scripts/test.sh -q
echo "== all checks passed =="
