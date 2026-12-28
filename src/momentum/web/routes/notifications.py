"""Settings > Notifications: switches, quiet hours, budget, gap, snooze, a test button, status lines and the inbox."""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.daemon import prefs, tick
from momentum.daemon.loop import default_notifiers
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import Notification, Notifier
from momentum.services import context
from momentum.timeutil.zones import utc_to_local
from momentum.web import queries
from momentum.web.core import FormData, Req, redirect, render, session, to_int

router = APIRouter()

TEST_TITLE = "Momentum test notification"
TEST_BODY = "If you can read this, desktop notifications work."
INBOX_LIMIT = 20
LAST_TEST_KEY = "notify_last_test"


def default_desktop_probe() -> str | None:
    """A cheap look (no connection is opened): why a desktop notification could not work, or None."""
    has_bus = bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS")) or Path(f"/run/user/{os.getuid()}/bus").exists()
    if not has_bus and shutil.which("notify-send") is None:
        return "no desktop session bus and no notify-send were found"
    return None


def desktop_status(c: Req) -> tuple[str, str]:
    """(state, sentence). State is `working`, `unavailable` or `untested`; the sentence always says it in words."""
    last = repo.get_setting(c.db, LAST_TEST_KEY)
    if isinstance(last, dict) and "ok" in last:
        when = utc_to_local(datetime.fromtimestamp(int(last.get("at", 0)), UTC), c.tz).strftime("%Y-%m-%d %H:%M")
        if last["ok"]:
            return "working", f"Desktop notifications: working (the test at {when} was delivered)."
        return "unavailable", f"Desktop notifications: not available: {str(last.get('error') or 'unknown error')[:200]}"
    probe = c.app.desktop_probe or default_desktop_probe
    reason = probe()
    if reason:
        return "unavailable", f"Desktop notifications: not available: {reason}."
    return "untested", "Desktop notifications: not tested yet. Press Send a test notification."


def service_status(c: Req) -> tuple[bool, str]:
    age = tick.heartbeat_age(c.db, c.app.clock)
    if age is None or age > tick.HEARTBEAT_STALE_S:
        return False, "Reminder service: not running. Nothing is sent until it runs; see Enable notifications below."
    return True, f"Reminder service: running (last check {int(age)} seconds ago)."


def _chain(c: Req) -> list[Notifier]:
    return c.app.notifiers() if c.app.notifiers else default_notifiers()


def _page(c: Req) -> HTMLResponse:
    chosen = prefs.load(c.db)
    now_s = int(c.now.timestamp())
    state, state_text = desktop_status(c)
    running, running_text = service_status(c)
    inbox = [
        {
            "when": utc_to_local(datetime.fromtimestamp(n["created_utc"], UTC), c.tz).strftime("%Y-%m-%d %H:%M"),
            "title": n["title"],
            "body": n["body"],
            "kind": n["kind"],
            "result": {
                "desktop": "shown on the desktop",
                "capture": "captured",
                "inbox_only": "kept in this inbox only",
            }.get(n["channel"], n["channel"])
            if n["delivered_ok"] or n["channel"] == "inbox_only"
            else "could not be shown",
            "unread": n["read_utc"] is None,
        }
        for n in queries.notifications(c.db, INBOX_LIMIT)
    ]
    snooze_left = -(-(chosen.snooze_until - now_s) // 60) if prefs.snoozed(chosen, now_s) else 0
    return render(
        c,
        "notifications.html",
        "Notifications",
        flash=c.flash,
        prefs=chosen,
        groups=[(gid, label, desc, chosen.group_on(gid)) for gid, label, desc, _k in prefs.GROUPS],
        settings=c.settings,
        state=state,
        state_text=state_text,
        running=running,
        running_text=running_text,
        snooze_left=snooze_left,
        snooze_choices=prefs.SNOOZE_CHOICES_MIN,
        inbox=inbox,
        unread=sum(1 for n in inbox if n["unread"]),
    )


@router.get("/settings/notifications", response_class=HTMLResponse)
def notifications_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        return _page(c)


def _saved(c: Req, action: Any, ok: str = "Saved.") -> RedirectResponse:
    try:
        action()
    except ValueError as exc:
        return redirect(c, "/settings/notifications", str(exc), "error")
    return redirect(c, "/settings/notifications", ok)


@router.post("/settings/notifications/switches")
def switches(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        return _saved(
            c,
            lambda: prefs.save_switches(
                c.db,
                master=form.get("master") == "on",
                groups={gid: form.get(f"kind_{gid}") == "on" for gid, *_ in prefs.GROUPS},
                now_s=int(c.now.timestamp()),
            ),
        )


@router.post("/settings/notifications/quiet")
def quiet(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        return _saved(
            c, lambda: context.set_quiet_hours(c.db, form.get("quiet_start", ""), form.get("quiet_end", ""), now=c.now)
        )


@router.post("/settings/notifications/limits")
def limits(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:

        def go() -> None:
            budget, gap = to_int(form.get("budget")), to_int(form.get("min_gap"))
            if budget is None or gap is None:
                raise ValueError("Enter a number for the daily budget and for the minimum gap.")
            context.set_nudge_budget(c.db, budget, now=c.now)
            prefs.save_gap(c.db, gap, now_s=int(c.now.timestamp()))

        return _saved(c, go)


@router.post("/settings/notifications/snooze")
def snooze(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        try:
            minutes = to_int(form.get("minutes")) or 0
            prefs.set_snooze(c.db, minutes, now_s=int(c.now.timestamp()))
        except ValueError as exc:
            return redirect(c, "/settings/notifications", str(exc), "error")
        text = f"Notifications are paused for {minutes} minutes." if minutes else "Notifications are on again."
        return redirect(c, "/settings/notifications", text)


@router.post("/settings/notifications/test")
def send_test(request: Request) -> RedirectResponse:
    """Always sends, whatever the switches, quiet hours or snooze say: the person asked for it just now."""
    with session(request) as c:
        now_s = int(c.now.timestamp())
        note = Notification(kind="system", title=TEST_TITLE, body=TEST_BODY, soft=False)
        errors: list[str] = []
        channel, ok = "desktop", False
        chain = _chain(c)
        try:
            for notifier in chain:
                try:
                    out = notifier.send(note)
                except Exception as exc:
                    errors.append(f"{type(notifier).__name__}: {exc}")
                    continue
                if out.ok:
                    ok, channel = True, str(getattr(notifier, "channel", "desktop"))
                    break
                errors.append(out.error or f"{type(notifier).__name__} failed")
        finally:
            for notifier in chain:
                closer = getattr(notifier, "close", None)
                if callable(closer):
                    closer()
        error = "; ".join(errors)[:300] if not ok else None
        if not ok and not errors:
            error = "no notifier is configured"
        with write_tx(c.db):
            repo.insert_notification(
                c.db,
                now_s,
                kind="system",
                soft=0,
                local_date=c.today.isoformat(),
                title=TEST_TITLE,
                body=TEST_BODY,
                channel=channel if ok else "desktop",
                delivered_ok=int(ok),
                error=error,
            )
            repo.set_setting(c.db, LAST_TEST_KEY, {"ok": ok, "at": now_s, "error": error}, now_s)
        if ok:
            return redirect(c, "/settings/notifications", "The test was sent. Look for it on your desktop.")
        return redirect(c, "/settings/notifications", f"The test could not be shown: {error}", "error")


@router.post("/settings/notifications/read")
def mark_read(request: Request) -> RedirectResponse:
    with session(request) as c:
        with write_tx(c.db):
            c.db.execute("UPDATE notifications SET read_utc=? WHERE read_utc IS NULL", (int(c.now.timestamp()),))
        return redirect(c, "/settings/notifications", "Marked as read.")
