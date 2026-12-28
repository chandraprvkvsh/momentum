"""Plan: week view, propose schedule (additions only), the morning replan menu, interruptions."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.planner import focus as focus_planner
from momentum.services import context, plan, tasks_ops
from momentum.web import views
from momentum.web.core import FormData, redirect, render, session, to_int
from momentum.web.routes.common import crisis_page, get_llm

router = APIRouter()
OPTION_LABEL = {
    "carry": "Carry to tomorrow",
    "shrink": "Shrink it",
    "defer": "Defer to another day",
    "split": "Split in two",
    "drop": "Stop tracking",
}
STATUS_LABEL = {"done": "done", "slipped": "time passed", "cancelled": "cancelled", "committed": "planned"}
_BATCH = re.compile(r"[0-9a-f]{32}")


@router.get("/plan", response_class=HTMLResponse)
def plan_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        days = []
        for d in plan.week_view(c.db, now=c.now, tz=c.tz, settings=c.settings):
            blocks = [
                {
                    "title": b["title"],
                    "start": views.hhmm(b["start_local"]),
                    "end": views.hhmm(b["end_local"]),
                    "status": b["status"],
                    "status_label": STATUS_LABEL.get(b["status"], b["status"]),
                }
                for b in d.blocks
            ]
            days.append(
                {
                    "weekday": d.weekday,
                    "date": d.date.isoformat(),
                    "blocks": blocks,
                    "planned_min": d.planned_min,
                    "cap_min": d.cap_min,
                    "over_cap": d.over_cap,
                    "reminders_due": d.reminders_due,
                }
            )
        batch_id = request.query_params.get("batch", "")
        batch: dict[str, Any] | None = None
        info: dict[str, Any] = {"unplaced": [], "conflicts": []}
        if _BATCH.fullmatch(batch_id):
            batch = views.batch_view(c.db, batch_id)
            info = plan.schedule_batch_info(c.db, batch_id)
        return render(
            c,
            "plan.html",
            "Plan",
            flash=flash,
            days=days,
            batch=batch,
            unplaced=info.get("unplaced", []),
            conflicts=info.get("conflicts", []),
            default_windows=bool(info.get("default_windows")),
            default_windows_label=context.DEFAULT_WINDOWS_LABEL,
            here=f"/plan?batch={batch_id}" if batch is not None else "/plan",
        )


@router.post("/plan/propose")
def propose(request: Request) -> RedirectResponse:
    with session(request) as c:
        res = plan.propose_schedule(c.db, now=c.now, tz=c.tz, settings=c.settings)
        return redirect(c, f"/plan?batch={res.batch_id}", "These are proposals. Nothing is scheduled until you accept.")


@router.post("/plan/today")
def plan_my_day(request: Request) -> RedirectResponse:
    """One batch of proposed additions for today only. Nothing is scheduled until the person accepts."""
    with session(request) as c:
        res = plan.plan_today(c.db, now=c.now, tz=c.tz, settings=c.settings)
        return redirect(
            c,
            f"/plan?batch={res.batch_id}",
            "This is a plan for today. These are proposals. Nothing is scheduled until you accept.",
        )


@router.post("/tasks/{task_id}/plan-it")
def plan_it(task_id: int, request: Request) -> RedirectResponse:
    """Propose a block today for one task from today's list. Tasks outside the list are refused."""
    with session(request) as c:
        listed = {i.task_id for i in focus_planner.load(c.db, c.now, c.tz, c.settings).ranked}
        if task_id not in listed:
            return redirect(c, "/", "That task is not in today's list, so nothing was planned.", "error")
        res = plan.plan_today(c.db, now=c.now, tz=c.tz, settings=c.settings, task_ids=[task_id])
        return redirect(
            c, f"/plan?batch={res.batch_id}", "This is a proposal. Nothing is scheduled until you accept it."
        )


@router.post("/plan/interrupt")
def interrupt(request: Request) -> RedirectResponse:
    with session(request) as c:
        res = plan.propose_interruption(c.db, now=c.now, tz=c.tz, settings=c.settings)
        return redirect(
            c,
            f"/plan?batch={res.batch_id}",
            "Here are new slots for what was planned. Nothing changes until you accept.",
        )


@router.get("/plan/morning", response_class=HTMLResponse)
def morning(request: Request) -> HTMLResponse:
    with session(request) as c:
        menu = plan.morning_menu(c.db, now=c.now, tz=c.tz, llm=None, settings=c.settings)
        items = []
        for it in menu.items:
            items.append(
                {
                    "task_id": it.task_id,
                    "title": it.title,
                    "slips": it.slips,
                    "suggested_label": OPTION_LABEL.get(it.suggested or "", ""),
                    "options": [
                        {
                            "option": o.option,
                            "label": OPTION_LABEL.get(o.option, o.option),
                            "feasible": o.feasible and o.option in it.allowed,
                            "reason": o.reason,
                        }
                        for o in it.options
                    ],
                }
            )
        return render(c, "morning.html", "Replan", flash=c.flash, items=items)


@router.post("/plan/morning/suggest")
def morning_suggest(request: Request) -> Any:
    with session(request) as c:
        if c.app.llm is None:
            return redirect(c, "/plan/morning", "No assistant endpoint is set up. Use the options below.", "error")
        menu = plan.morning_menu(c.db, now=c.now, tz=c.tz, llm=get_llm(c), settings=c.settings, sweep_first=False)
        if menu.status == "crisis":
            return crisis_page(c, menu.message or "")
        if menu.batch_id:
            return redirect(c, f"/capture?batch={menu.batch_id}", "Suggestions are proposals. Accept only what fits.")
        return redirect(c, "/plan/morning", menu.message or "No suggestions this time. The options below still work.")


@router.post("/tasks/{task_id}/option")
def option(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        choice = form.get("option", "")
        when: dict[str, Any] | None = None
        steps: list[str] | None = None
        try:
            if choice == "defer":
                days = to_int(form.get("days"))
                if days is None:
                    days = 1
                if not 1 <= days <= 14:
                    raise ValueError("Pick a day within the next two weeks.")
                when = {"type": "relative_day", "days": days, "part_of_day": "morning"}
            if choice == "split":
                steps = [s.strip() for s in (form.get("step1", ""), form.get("step2", "")) if s.strip()]
            made = tasks_ops.propose_option(c.db, task_id, choice, now=c.now, tz=c.tz, when=when, next_actions=steps)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/plan/morning", str(exc), "error")
        note = (
            "Stopping needs your own mark that you no longer want it, so this became a smaller step instead."
            if made.converted
            else "This is a proposal. Nothing changes until you accept it."
        )
        return redirect(c, "/capture", note)
