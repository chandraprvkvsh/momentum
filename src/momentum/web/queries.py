"""Read-only lookups for pages that no service covers (reminder lists, notification log, goal tree)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from momentum.db import repo
from momentum.services import habits
from momentum.timeutil.zones import utc_to_local

LIVE = ("pending", "claimed", "delivered", "snoozed", "digested")


def _instances(db: sqlite3.Connection, where: str, params: tuple[Any, ...], limit: int = 50) -> list[dict[str, Any]]:
    sql = (
        "SELECT i.id, i.due_local, i.due_utc, i.status, i.snooze_count, i.dst_adjusted, r.title, r.class AS klass "  # noqa: S608 - `where` is a fixed fragment, values are bound
        "FROM reminder_instances i JOIN reminders r ON r.id=i.reminder_id "
        f"WHERE {where} ORDER BY i.due_utc, i.id LIMIT ?"
    )
    return [dict(r) for r in db.execute(sql, (*params, limit)).fetchall()]


def _live_marks() -> str:
    return ", ".join("?" for _ in LIVE)


def today_instances(db: sqlite3.Connection, now: datetime, tz: str) -> list[dict[str, Any]]:
    day = utc_to_local(now, tz).date().isoformat()
    return _instances(db, f"substr(i.due_local,1,10)=? AND i.status IN ({_live_marks()})", (day, *LIVE))


def next_reminder(db: sqlite3.Connection, now: datetime) -> dict[str, Any] | None:
    rows = _instances(db, "i.due_utc>=? AND i.status IN ('pending','snoozed')", (int(now.timestamp()),), limit=1)
    return rows[0] if rows else None


def upcoming(db: sqlite3.Connection, now: datetime, days: int = 14) -> list[dict[str, Any]]:
    start = int(now.timestamp())
    return _instances(
        db,
        "i.due_utc>=? AND i.due_utc<=? AND i.status IN ('pending','snoozed')",
        (start, start + days * 86400),
        limit=60,
    )


REMINDERS_SHOWN = 200
TASKS_PER_PROJECT = 50
"""Long lists are cut to this many rows with the real count shown and a link to the whole list (`?all=1`)."""


def reminders(db: sqlite3.Connection, limit: int | None = None) -> list[dict[str, Any]]:
    out = []
    for r in repo.list_reminders(db)[:limit]:
        rec = repo.get_recurrence(db, r["recurrence_id"]) if r["recurrence_id"] else None
        out.append(
            {
                "id": r["id"],
                "title": r["title"],
                "when": habits.cadence(rec) if rec else (r["fire_local"] or "").replace("T", " "),
                "repeats": rec is not None,
                "klass": r["class"],
                "active": bool(r["active"]),
            }
        )
    return out


def notifications(db: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    sql = (
        "SELECT n.id, n.kind, n.soft, n.title, n.body, n.channel, n.delivered_ok, n.dnd_active, n.created_utc, "
        "n.read_utc, i.late_by_s, i.snooze_count FROM notifications n "
        "LEFT JOIN reminder_instances i ON i.id=n.instance_id ORDER BY n.created_utc DESC, n.id DESC LIMIT ?"
    )
    return [dict(r) for r in db.execute(sql, (limit,)).fetchall()]


def goal_tree(db: sqlite3.Connection, task_limit: int | None = TASKS_PER_PROJECT) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for g in repo.list_goals(db):
        projects = []
        for p in repo.list_projects(db, goal_id=g["id"]):
            rows = repo.list_tasks(db, project_id=p["id"])
            tasks = [{"id": t["id"], "title": t["title"], "status": t["status"]} for t in rows[:task_limit]]
            projects.append(
                {
                    "id": p["id"],
                    "title": p["title"],
                    "status": p["status"],
                    "outcome": p["outcome"],
                    "tasks": tasks,
                    "task_total": len(rows),
                }
            )
        out.append(
            {
                "id": g["id"],
                "statement": g["statement"],
                "why": g["why"],
                "target_date": g["target_date"],
                "status": g["status"],
                "cadence": g["review_cadence"],
                "projects": projects,
            }
        )
    return out
