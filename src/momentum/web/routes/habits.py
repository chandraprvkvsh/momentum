"""Habits: recurring reminders with plain week counts, and the offer of a smaller version after two quiet days."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.services import habits, proposals
from momentum.web.core import redirect, render, session

router = APIRouter()
OFFER_TEXT = {
    "not_habit": "That item cannot be made smaller here.",
    "no_task": "That item cannot be made smaller here.",
    "not_needed": "Nothing to change: the last days were ticked off.",
    "hold": "Offers are paused for a few days.",
    "open": "A smaller version is already waiting on the Capture page. Decide on that one first.",
    "cooldown": "This one was offered a change recently, so it is left alone for now.",
    "daily_limit": "One offer a day is the limit. Try again tomorrow.",
}


@router.get("/habits", response_class=HTMLResponse)
def habits_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        items = [
            {
                "title": h.title,
                "cadence": h.cadence,
                "this_week": habits.count_line(h.this_week),
                "last_week": habits.count_line(h.last_week, last=True),
                "task_id": h.task_id,
                "can_offer": h.offer == "available",
                "waiting": h.offer == "open",
            }
            for h in habits.list_habits(c.db, now=c.now, tz=c.tz)
        ]
        return render(c, "habits.html", "Habits", flash=c.flash, habits=items)


@router.post("/habits/{task_id}/offer")
def offer(task_id: int, request: Request) -> RedirectResponse:
    with session(request) as c:
        res = habits.offer_shrink(c.db, task_id, now=c.now, tz=c.tz)
        if res.status != "created" or res.proposal_id is None:
            return redirect(c, "/habits", OFFER_TEXT.get(res.status, "Nothing was offered."))
        prop = proposals.get_proposal(c.db, res.proposal_id)
        batch = prop.batch_id if prop is not None else ""
        return redirect(c, f"/capture?batch={batch}", "Here is a smaller version. Nothing changes until you accept it.")
