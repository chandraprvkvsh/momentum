"""Reminders: list, upcoming, quiet hours and Do Not Disturb status, nudge budget used today."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from momentum.daemon import budget
from momentum.timeutil.zones import utc_to_local
from momentum.web import copy as web_copy
from momentum.web import queries
from momentum.web.core import render, session

router = APIRouter()


def late_label(seconds: int | None) -> str:
    if not seconds or seconds < 60:
        return ""
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


@router.get("/reminders", response_class=HTMLResponse)
def reminders_page(request: Request) -> HTMLResponse:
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
            reminders=queries.reminders(c.db),
            log=log,
        )
