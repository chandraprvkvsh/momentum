"""Bulk delete and its undo (`POST /tasks/drop`, `/tasks/restore`), 26 December: "delete the previous tasks", "undo"."""

from __future__ import annotations

from datetime import timedelta

from webhelpers import Site

from momentum.db import repo
from momentum.services import tasks_ops


def _add(site: Site, *titles: str) -> list[int]:
    return [tasks_ops.add_task_manually(site.db, t, now=site.now) for t in titles]


def _statuses(site: Site, ids: list[int]) -> list[str]:
    return [repo.get_task(site.db, i)["status"] for i in ids]


def _post(site: Site, what: str, ids: list[int]) -> str | None:
    resp = site.web.post(f"/tasks/{what}", {"ids": ",".join(map(str, ids))})
    assert resp.status_code == 303
    return resp.headers.get(f"x-task-{what}ped" if what == "drop" else "x-task-restored")


def test_drop_and_restore_many(site: Site) -> None:
    ids, other = _add(site, "one", "two", "three"), _add(site, "stays")
    assert _post(site, "drop", ids) == "3"
    assert _statuses(site, ids + other) == ["dropped"] * 3 + ["active"]
    assert _post(site, "restore", ids) == "3"
    assert _statuses(site, ids) == ["active"] * 3
    assert _post(site, "restore", ids) == "0"


def test_all_or_nothing(site: Site) -> None:
    ids = _add(site, "one", "two")
    tasks_ops.mark_done(site.db, ids[1], now=site.now)
    for bad in (ids, [ids[0], 999999]):
        assert _post(site, "drop", bad) is None
        assert _statuses(site, ids) == ["active", "done"]
    for raw in ("", "x", "1;2", "-1", "0"):
        assert "x-task-dropped" not in site.web.post("/tasks/drop", {"ids": raw}).headers
    assert _statuses(site, ids) == ["active", "done"]


def test_reminders_and_blocks_go_and_come_back(site: Site) -> None:
    [tid] = _add(site, "call the plumber")
    now, soon = int(site.now.timestamp()), int((site.now + timedelta(hours=2)).timestamp())
    past = now - 60
    rid = site.db.execute(
        "INSERT INTO reminders(task_id,title,fire_local,tz,class,active,created_utc) VALUES(?,?,?,?,'explicit',1,?)",
        (tid, "call the plumber", "2027-01-05T10:00", "Asia/Kolkata", now),
    ).lastrowid
    for key, due in (("a", soon), ("b", past)):
        site.db.execute(
            "INSERT INTO reminder_instances(reminder_id,occurrence_key,due_local,tz,due_utc) VALUES(?,?,?,?,?)",
            (rid, key, "2027-01-05T10:00", "Asia/Kolkata", due),
        )
    site.db.commit()

    def state() -> tuple[int, list[str]]:
        rows = site.db.execute(
            "SELECT status FROM reminder_instances WHERE reminder_id=? ORDER BY occurrence_key", (rid,)
        )
        active = site.db.execute("SELECT active FROM reminders WHERE id=?", (rid,)).fetchone()[0]
        return active, [r[0] for r in rows]

    tasks_ops.drop_tasks(site.db, [tid], now=site.now)
    assert state() == (0, ["cancelled", "cancelled"])
    tasks_ops.restore_tasks(site.db, [tid], now=site.now)
    assert state() == (1, ["pending", "cancelled"])  # a time that has passed does not fire late


def test_a_task_dropped_another_way_is_not_restored(site: Site) -> None:
    [tid] = _add(site, "one")
    repo.update_row(site.db, "tasks", tid, {"status": "dropped"}, now_utc=0)
    site.db.commit()
    assert _post(site, "restore", [tid]) == "0"
    assert _statuses(site, [tid]) == ["dropped"]
