"""The owner's own priority change on a task (the assistant's approved "make the pitch deck high priority").

Written directly, no model, no proposal, audited as actor `user` (like `tasks_ops.add_task_manually`). The Planner's
scale: 1 high, 2 normal, 3 low. Only an active task can be changed.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from momentum.db import repo
from momentum.db.connection import write_tx

__all__ = ["PRIORITIES", "set_priority"]

PRIORITIES = (1, 2, 3)


def set_priority(db: sqlite3.Connection, task_id: int, priority: int, *, now: datetime) -> bool:
    """Set an active task's priority. Returns False when it already had it. LookupError for an unknown task,
    ValueError for a value outside 1-3 or a task that is not active."""
    if priority not in PRIORITIES:
        raise ValueError("Priority is 1 (high), 2 (normal) or 3 (low).")
    now_s = int(now.timestamp())
    with write_tx(db):
        task = repo.get_task(db, task_id)
        if task is None:
            raise LookupError(f"task {task_id} not found")
        if task["status"] != "active":
            raise ValueError(f"Task {task_id} is {task['status']}, so its priority was not changed.")
        if task["priority"] == priority:
            return False
        repo.update_row(db, "tasks", task_id, {"priority": priority}, now_utc=now_s)
        repo.write_audit(
            db, now_s, table_name="tasks", row_id=task_id, action="update", actor="user",
            diff={"priority": priority, "manual": True},
        )  # fmt: skip
    return True
