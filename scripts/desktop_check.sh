#!/usr/bin/env bash
# MANUAL desktop check. Shows ONE real banner titled "Momentum test".
# Uses a temporary database and temporary XDG directories: your real data is never touched.
# Needs a session bus (DBUS_SESSION_BUS_ADDRESS) and `dbus-monitor`. Prints PASS or FAIL.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
TITLE="Momentum test"

[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || { echo "FAIL: no session bus (DBUS_SESSION_BUS_ADDRESS is empty)"; exit 1; }
command -v dbus-monitor >/dev/null || { echo "FAIL: dbus-monitor not found"; exit 1; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/momentum-desktop-check.XXXXXX")"
MON_PID=""
cleanup() {
  [ -n "$MON_PID" ] && kill "$MON_PID" 2>/dev/null || true
  rm -rf "$TMP"
}
trap cleanup EXIT

# Never the real data directory.
export XDG_DATA_HOME="$TMP/data" XDG_CONFIG_HOME="$TMP/config" XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-$TMP/run}"
DB="$TMP/data/momentum/app.db"
case "$DB" in "$TMP"/*) ;; *) echo "FAIL: database path is outside the temp dir"; exit 1;; esac

"$PY" - "$DB" "$TITLE" <<'PY'
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from momentum.db import connection, migrate, repo

db_path, title = Path(sys.argv[1]), sys.argv[2]
conn = connection.connect(db_path)
migrate.migrate(conn, backups_dir=db_path.parent / "backups")
now = datetime.now(UTC)
due = now + timedelta(seconds=20)
repo.set_setting(conn, "current_tz", "UTC", int(now.timestamp()))
rid = repo.insert_reminder(conn, int(now.timestamp()), title=title, fire_local=due.strftime("%Y-%m-%dT%H:%M"),
                           tz="UTC", time_mode="fixed_zone", **{"class": "explicit"})
repo.insert_instance_once(conn, reminder_id=rid, occurrence_key="once", due_local=due.strftime("%Y-%m-%dT%H:%M"),
                          tz="UTC", due_utc=int(due.timestamp()))
conn.close()
PY

dbus-monitor --session "interface='org.freedesktop.Notifications'" >"$TMP/monitor.log" 2>&1 &
MON_PID=$!
sleep 1
echo "scheduled one explicit reminder 20 s ahead; running the daemon for about 45 s..."
"$PY" -m momentum.daemon.loop --db "$DB" --tick-seconds 5 --max-seconds 45 || true
sleep 1

STATUS="$("$PY" - "$DB" <<'PY'
import sys
from momentum.db import connection
c = connection.connect(sys.argv[1])
print(c.execute("SELECT status FROM reminder_instances").fetchone()[0])
PY
)"
NOTIFY_LINE="$(grep -m1 'member=Notify$' "$TMP/monitor.log" || true)"
TITLE_LINE="$(grep -m1 "string \"$TITLE\"" "$TMP/monitor.log" || true)"
if [ -n "$NOTIFY_LINE" ] && [ -n "$TITLE_LINE" ] && [ "$STATUS" = "delivered" ]; then
  echo "captured: $NOTIFY_LINE"
  echo "title:    $TITLE_LINE"
  echo "PASS"
else
  echo "instance status: $STATUS"
  echo "FAIL: no Notify call with the expected title was captured"
  exit 1
fi
