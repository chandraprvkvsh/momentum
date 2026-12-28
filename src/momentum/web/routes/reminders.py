"""Reminders: list, upcoming, quiet hours and Do Not Disturb status, nudge budget used today."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from momentum import safety
from momentum.daemon import budget
from momentum.daemon.tick import materialise_reminder
from momentum.db import repo
from momentum.llm import injection
from momentum.services import repeating, tasks_ops
from momentum.timeutil.zones import utc_to_local
from momentum.web import copy as web_copy
from momentum.web import queries
from momentum.web.core import FormData, redirect, render, session
from momentum.web.routes.common import crisis_page

router = APIRouter()


def late_label(seconds: int | None) -> str:
    if not seconds or seconds < 60:
        return ""
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


@router.get("/reminders", response_class=HTMLResponse)
def reminders_page(request: Request) -> HTMLResponse:
    show_all = request.query_params.get("all") == "1"
    with session(request) as c:
        settings = c.settings
        dnd = c.app.dnd_probe()
        log = [
            {
                "when": utc_to_local(datetime.fromtimestamp(n["created_utc"], UTC), c.tz).strftime("%Y-%m-%d %H:%M"),
                "title": n["title"],
                "channel": n["channel"],
                "delivered_ok": n["delivered_ok"],
                "dnd": {1: "on", 0: "off"}.get(n["dnd_active"], "unknown"),
                "late": late_label(n["late_by_s"]),
            }
            for n in queries.notifications(c.db)
        ]
        return render(
            c,
            "reminders.html",
            "Reminders",
            flash=c.flash,
            settings=settings,
            used=budget.soft_sent_today(c.db, c.now, c.tz),
            quiet_text=web_copy.COPY["quiet_on" if budget.in_quiet(c.now, c.tz, settings) else "quiet_off"],
            dnd={True: "on", False: "off", None: "unknown"}[dnd],
            upcoming=queries.upcoming(c.db, c.now),
            reminders=queries.reminders(c.db, None if show_all else queries.REMINDERS_SHOWN),
            reminders_total=repo.count_reminders(c.db),
            reminders_shown_max=queries.REMINDERS_SHOWN,
            log=log,
        )


@router.post("/reminders/manual", response_model=None)
def manual_reminder(request: Request, form: FormData) -> Any:
    """Add a one-off reminder directly (the user's own explicit action; no model, no proposal). The crisis detector
    runs first: crisis wording is never stored. 303 to /reminders with `X-Reminder-Id` on success, else 303 + text.
    With `repeat` (a closed vocabulary, see services/repeating.py) the reminder repeats from `when` on."""
    with session(request) as c:
        title = form.get("title", "") or ""
        if safety.detect_crisis(injection.sanitise_user_text(title)).hit:
            page = crisis_page(c, safety.crisis_copy(c.app.region).text)
            page.headers["X-Capture-Outcome"] = "held"
            return page
        repeat = (form.get("repeat", "") or "").strip()  # wave 40: daily | weekdays | weekly:MO,TH | monthly:5
        try:
            if repeat:
                rid, created = repeating.add_repeating_reminder_manually(
                    c.db, title, form.get("when", "") or "", repeat, now=c.now, tz=c.tz
                )
            else:
                rid, created = tasks_ops.add_reminder_manually(
                    c.db, title, form.get("when", "") or "", now=c.now, tz=c.tz
                )
        except ValueError as exc:
            return redirect(c, "/reminders", str(exc), "error")
        resp = redirect(c, "/reminders", "Reminder added." if created else "That reminder was already there.")
        resp.headers["X-Reminder-Id"] = str(rid)
        if repeat:
            resp.headers["X-Reminder-Repeat"] = repeat  # tells the assistant this Planner wrote a repeating one
        return resp


@router.post("/reminders/{reminder_id}/stop", response_model=None)
def stop_reminder(reminder_id: int, request: Request, form: FormData) -> Any:
    """Switch a reminder off (repeating ones too). 303 with `X-Reminder-Stopped` on success, else 303 + text."""
    with session(request) as c:
        if not tasks_ops.stop_reminder(c.db, reminder_id, now=c.now):
            return redirect(c, "/reminders", "That reminder is already switched off.", "error")
        resp = redirect(c, "/reminders", "Reminder stopped.")
        resp.headers["X-Reminder-Stopped"] = str(reminder_id)
        return resp


@router.post("/reminders/{reminder_id}/move", response_model=None)
def move_reminder(reminder_id: int, request: Request, form: FormData) -> Any:
    """A new time for a one-off reminder. 303 with `X-Reminder-Moved` on success, else 303 + text."""
    with session(request) as c:
        try:
            ok = tasks_ops.move_reminder(c.db, reminder_id, form.get("when", "") or "", now=c.now, tz=c.tz)
        except ValueError as exc:
            return redirect(c, "/reminders", str(exc), "error")
        if not ok:
            return redirect(c, "/reminders", "That reminder cannot be moved.", "error")
        resp = redirect(c, "/reminders", "Reminder moved.")
        resp.headers["X-Reminder-Moved"] = str(reminder_id)
        return resp


@router.post("/reminders/{reminder_id}/pickup", response_model=None)
def pickup_reminder(reminder_id: int, request: Request, form: FormData) -> Any:
    """Wave 48: give a reminder the reminder clock has not picked up yet its occurrence, exactly as the clock would
    (idempotent), so it can be snoozed or acknowledged through `/instances/{id}/...`. 303 to /reminders with
    `X-Reminder-Instance-Id` when the reminder has an open occurrence, else 303 + text."""
    with session(request) as c:
        iid = materialise_reminder(c.db, reminder_id, c.tz)
        if iid is None:
            return redirect(c, "/reminders", "That reminder is switched off or already handled.", "error")
        resp = redirect(c, "/reminders", "Reminder picked up.")
        resp.headers["X-Reminder-Instance-Id"] = str(iid)
        return resp
