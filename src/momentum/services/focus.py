"""'What matters today': the code's focus list, an optional model reorder inside its top 5, and 'Not today'.

Opening the page never calls the model (`llm=None`). Only an explicit Explain click passes one. The model sees only the
code's top 5 (so it cannot add or surface anything else), may only reorder them, and its one reason is kept only when
it cites a fact the code computed (a reason code present on the shown items); otherwise a fixed template is used.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM
from momentum.llm import copy_rules
from momentum.llm import tasks as llm_tasks
from momentum.llm.validate import RankCandidate
from momentum.planner import focus as fc
from momentum.planner.focus import FocusItem, FocusList
from momentum.services import context
from momentum.timeutil.zones import utc_to_local

__all__ = ["TEMPLATE_REASON", "FocusView", "chips", "focus_view", "not_today", "reason_cites_code"]

TEMPLATE_REASON = "The order uses the facts shown on each item."
_PRIORITY = {1: "high", 2: "normal", 3: "low"}
_EXTRA_BANNED = re.compile(r"\b(streaks?|scores?|points|leaderboard|ranking)\b", re.IGNORECASE)
_URL_OR_EMAIL = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.-]+|://", re.IGNORECASE)
_KEYWORDS: dict[str, tuple[str, ...]] = {
    "due_soon": ("due", "today", "tomorrow"),
    "infeasible_soon": ("fit", "enough time", "tight"),
    "unblocks": ("block", "unblock", "waiting"),
    "goal_link": ("goal",),
    "carried": ("carried", "slipped", "moved"),
    "priority": ("priority", "high"),
    "pinned": ("planned", "scheduled"),
}


@dataclass(slots=True)
class FocusView:
    focus: FocusList
    shown: list[FocusItem]
    source: str = "code"
    """'code' (the code's order) or 'model' (the model reordered inside the top 5)."""
    reason: str = ""
    status: str = "ok"
    message: str | None = None
    llm_calls: int = 0
    flag_notice: str | None = None


def chips(item: FocusItem) -> list[str]:
    """The reason chips of one item, in code order."""
    return [fc.reason_text(r) for r in item.reasons]


def reason_cites_code(reason: str, items: Sequence[FocusItem]) -> bool:
    """True when the reason mentions a fact behind one of the reason codes present on the given items."""
    low = reason.lower()
    present = {r.code for it in items for r in it.reasons}
    return any(word in low for code in present for word in _KEYWORDS.get(code, ()))


def _clean_reason(reason: str, items: Sequence[FocusItem]) -> str:
    text = " ".join(reason.split())
    if (
        not text
        or len(text) > 140
        or _URL_OR_EMAIL.search(text)
        or copy_rules.lint(text)
        or _EXTRA_BANNED.search(text)
        or not reason_cites_code(text, items)
    ):
        return TEMPLATE_REASON
    return text


def _candidate(item: FocusItem) -> RankCandidate:
    return RankCandidate(
        id=item.task_id,
        title=item.title,
        est=item.estimate_min,
        blocks=item.dependents,
        priority=_PRIORITY.get(item.priority, "normal"),
        due_label=item.due_date.isoformat() if item.due_date else None,
        due_date=item.due_date,
        created=0,
    )


def focus_view(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    settings: Settings | None = None,
    llm: LLM | None = None,
    order: Sequence[int] | None = None,
    reason: str = "",
) -> FocusView:
    """The list for today. `llm` (an Explain click) may reorder inside the code's top 5; `order` re-applies an earlier
    suggestion after re-checking it against today's pool. Without either, this is code only and writes nothing."""
    settings = settings or context.get_settings(db)
    focus = fc.load(db, now, tz, settings)
    view = FocusView(focus, list(focus.shown))
    if order is not None:
        if any(tid in {i.task_id for i in focus.pool} for tid in order):
            view.shown = list(fc.reorder(focus, order))
            view.source = "model"
            view.reason = _clean_reason(reason, view.shown)
        return view
    if llm is None or len(focus.pool) < 2:
        return view
    goals = [r["statement"] for r in repo.list_goals(db, status="active")]
    ranked = llm_tasks.rank_today(
        [_candidate(i) for i in focus.pool], llm=llm, today=utc_to_local(now, tz).date(), goals=goals
    )
    view.llm_calls, view.flag_notice = ranked.llm_calls, ranked.flag_notice
    if ranked.status == "crisis":
        view.shown, view.status, view.message = [], "crisis", ranked.message
        return view
    if ranked.status == "ok" and ranked.top and not ranked.used_fallback:
        view.shown = list(fc.reorder(focus, ranked.top))
        view.source = "model"
        view.reason = _clean_reason(ranked.reason, view.shown)
    return view


def not_today(db: sqlite3.Connection, task_id: int, *, now: datetime, tz: str) -> bool:
    """The person sets a task aside for today: a `deferred` task event (actor user) and nothing else. No model.

    Returns False when it was already set aside today. Tomorrow the task is back in the list.
    """
    task = repo.get_task(db, task_id)
    if task is None:
        raise LookupError(f"no task {task_id}")
    if task["status"] != "active":
        raise ValueError(f"task {task_id} is {task['status']}")
    day = utc_to_local(now, tz).date().isoformat()
    if task_id in fc.not_today_ids(db, day):
        return False
    with write_tx(db):
        repo.add_task_event(db, task_id, "deferred", "user", int(now.timestamp()), {"not_today": day})
    return True
