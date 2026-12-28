"""Concurrency: conditional claim updates must never double-claim."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from momentum.db import connection as dbc
from momentum.db import migrate, repo

NOW = 1_800_000_000
THREADS = 50
INSTANCES = 10


def test_fifty_threads_claim_ten_instances_exactly_once(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    setup = dbc.connect(path)
    migrate.migrate(setup, backups_dir=tmp_path / "bk", now=datetime(2027, 1, 1, tzinfo=UTC))
    rid = repo.insert_reminder(setup, NOW, title="r", fire_local="2027-01-01T08:00", tz="UTC", **{"class": "explicit"})
    ids = []
    for day in range(INSTANCES):
        iid = repo.insert_instance_once(
            setup, reminder_id=rid, occurrence_key=f"2027-01-{day + 1:02d}", due_local="x", tz="UTC", due_utc=NOW
        )
        assert iid is not None
        ids.append(iid)
    setup.close()

    barrier = threading.Barrier(THREADS)
    wins: list[int] = []
    lock = threading.Lock()

    def worker(_n: int) -> int:
        conn = dbc.connect(path)
        mine = 0
        try:
            barrier.wait()
            for iid in ids:
                with dbc.write_tx(conn):
                    if repo.claim_instance(conn, iid, NOW):
                        mine += 1
                        with lock:
                            wins.append(iid)
        finally:
            conn.close()
        return mine

    with ThreadPoolExecutor(max_workers=THREADS) as pool:
        counts = list(pool.map(worker, range(THREADS)))

    assert sum(counts) == INSTANCES
    assert sorted(wins) == sorted(ids)
    check = dbc.connect(path)
    assert check.execute("SELECT count(*) FROM reminder_instances WHERE status='claimed'").fetchone()[0] == INSTANCES
    check.close()
