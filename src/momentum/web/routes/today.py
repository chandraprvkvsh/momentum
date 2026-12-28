"""Today: planned blocks, load against the cap, next reminder, restraint line, done, snooze, reschedule."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.balance import service as balance_service
from momentum.balance import store as balance_store
from momentum.services import appearance, focus, plan, proactive, tasks_ops
from momentum.services import bottlenecks as sb
from momentum.timeutil.zones import utc_to_local
from momentum.web import copy as web_copy
from momentum.web import queries, views
from momentum.web.core import FormData, Req, redirect, render, safe_next, session, to_int
from momentum.web.routes.balance import table_rows
from momentum.web.routes.bottlenecks import bottleneck_context
from momentum.web.routes.common import crisis_page, get_llm

router = APIRouter()

KIND_LABEL = {
    "block": "planned block",
    "carried": "carried over",
    "due_today": "due today",
    "due_earlier": "due earlier",
    "due_tomorrow": "due tomorrow",
}


def ensure_sweep(c: Req) -> None:
    """Past, not-done blocks become `slipped` once per local day (status only; nothing is moved)."""
    today = c.today.isoformat()
    if c.app.swept_on != today:
        plan.sweep(c.db, now=c.now, tz=c.tz)
        c.app.swept_on = today


def _item_view(it: Any, tz: str) -> dict[str, Any]:
    label = KIND_LABEL.get(it.kind, it.kind)
    if it.start_utc is not None:
        start = utc_to_local(it.start_utc, tz)
        label = f"{label}, {start:%H:%M}, {it.minutes} min"
    elif it.due_date is not None and it.kind != "due_today":
        label = f"{label} ({it.due_date.isoformat()})"
    return {"title": it.title, "task_id": it.task_id, "label": label}


def _explain_from_flash(flash: dict[str, Any] | None) -> tuple[list[int] | None, str]:
    """An earlier Explain result travels once in the flash store; its ids are re-checked against today's pool."""
    data = (flash or {}).get("explain")
    if not isinstance(data, dict):
        return None, ""
    order, reason = data.get("order"), data.get("reason")
    if not isinstance(order, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in order):
        return None, ""
    return order, reason if isinstance(reason, str) else ""


def _focus_view(item: Any) -> dict[str, Any]:
    note = "A smaller step may fit better." if any(r.code == "carried" for r in item.reasons) else ""
    return {
        "title": item.title,
        "task_id": item.task_id,
        "chips": focus.chips(item),
        "pinned": item.pinned,
        "minutes": f"about {item.need_min} min with buffer"
        if not item.pinned
        else f"{item.pinned_minutes} min planned",
        "note": note,
    }


def _adjustments(c: Req) -> dict[str, Any] | None:
    """The open bundle of suggested adjustments (P12) as proposal cards. Reads only; nothing here applies anything."""
    if proactive.get_mode(c.db) == "off":
        return None
    bundle = proactive.open_bundle(c.db, now=c.now)
    return views.batch_view(c.db, bundle[0].batch_id) if bundle else None


def _balance_glance(c: Req) -> dict[str, Any] | None:
    """This week's Balance counts for the Today card, in the Balance page's words. Nothing new is read: same tables,
    and the optional outside sources are never contacted from Today. None (card hidden) until targets are saved."""
    if not balance_store.has_saved_targets(c.db):
        return None
    view = balance_service.gather(c.db, now=c.now, tz=c.tz, settings=c.settings, use_sources=False)
    rows = [r for r in table_rows(view) if r["available"]]
    if not rows:
        return None
    for r in rows:  # data that exists but did not reach the target (short nights) is still a counted fact
        r["logged_note"] = (
            f"{r['logged']} night{'' if r['logged'] == 1 else 's'} logged" if r["logged"] > r["done"] else ""
        )
    return {"rows": rows, "nothing_yet": all(r["done"] == 0 and r["logged"] == 0 for r in rows)}


@router.get("/", response_class=HTMLResponse)
def today(request: Request) -> HTMLResponse:
    with session(request) as c:
        ensure_sweep(c)
        settings = c.settings
        flash = c.flash
        order, why = _explain_from_flash(flash)
        view = plan.today_view(c.db, now=c.now, tz=c.tz, settings=settings, llm=None)
        matters = focus.focus_view(c.db, now=c.now, tz=c.tz, settings=settings, order=order, reason=why)
        daily = view.plan
        items = [_item_view(i, c.tz) for i in daily.items]
        cards = appearance.get(c.db).visible_cards
        return render(
            c,
            "today.html",
            "Today",
            flash=flash,
            cards=cards,
            glance=_balance_glance(c) if "balance" in cards else None,
            date_label=f"{c.today:%A} {c.today.day} {c.today:%B %Y}",
            adjustments=_adjustments(c),
            cap=daily.cap_min,
            load=daily.load_min,
            load_shown=min(daily.load_min, daily.cap_min),
            items=items,
            matters=[_focus_view(i) for i in matters.shown],
            matters_reason=matters.reason,
            bottlenecks=bottleneck_context(c, flash, limit=sb.TODAY_LIMIT),
            can_explain=len([i for i in matters.shown if not i.pinned]) >= 2,
            restraint=web_copy.restraint_line(len(daily.items), daily.total_candidates, daily.over_cap_by),
            next_reminder=queries.next_reminder(c.db, c.now),
            reminders=queries.today_instances(c.db, c.now, c.tz),
            snooze_options=tasks_ops.snooze_options(now=c.now, tz=c.tz),
            unread=view.unread_inbox,
        )


@router.post("/today/explain")
def explain(request: Request) -> Any:
    """The only place Today calls the model: an explicit click. The model can only reorder the code's top 5."""
    with session(request) as c:
        if c.app.llm is None:
            return redirect(
                c, "/", "No assistant endpoint is set up. The order shown comes from your own data.", "error"
            )
        view = focus.focus_view(c.db, now=c.now, tz=c.tz, settings=c.settings, llm=get_llm(c))
        if view.status == "crisis":
            return crisis_page(c, view.message or "")
        if view.source != "model":
            return redirect(c, "/", "The order stays as it is. The reasons on each item still apply.")
        return redirect(
            c,
            "/",
            "The assistant reordered the top items. The reasons shown on each item come from your own data.",
            explain={"order": [i.task_id for i in view.shown if not i.pinned], "reason": view.reason},
        )


@router.post("/tasks/{task_id}/not-today")
def not_today(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        try:
            changed = focus.not_today(c.db, task_id, now=c.now, tz=c.tz)
        except (ValueError, LookupError):
            return redirect(c, target, "That task could not be set aside. Nothing was changed.", "error")
        return redirect(
            c, target, "Okay, not today. It can come back tomorrow." if changed else "Already set aside today."
        )


@router.post("/tasks/{task_id}/done")
def done(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        try:
            minutes = to_int(form.get("actual_min"))
            if minutes is not None and not 1 <= minutes <= 1440:
                raise ValueError("Minutes must be between 1 and 1440.")
            tasks_ops.mark_done(c.db, task_id, now=c.now, actual_min=minutes)
        except (ValueError, LookupError) as exc:
            return redirect(c, target, str(exc), "error")
        return redirect(c, target, "Marked done.")


def _id_list(raw: str) -> list[int]:
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if not all(p.isdigit() and len(p) < 12 for p in parts):
        raise ValueError("Task ids must be whole numbers.")
    return [int(p) for p in parts]


@router.post("/tasks/drop")
def drop(request: Request, form: FormData) -> RedirectResponse:
    """The user's own "delete these tasks" (the assistant's approved bulk delete). `X-Task-Dropped` on success."""
    with session(request) as c:
        try:
            n = tasks_ops.drop_tasks(c.db, _id_list(form.get("ids", "") or ""), now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/", str(exc), "error")
        resp = redirect(c, "/", f"Deleted {n} {'task' if n == 1 else 'tasks'}.")
        resp.headers["X-Task-Dropped"] = str(n)
        return resp


@router.post("/tasks/restore")
def restore(request: Request, form: FormData) -> RedirectResponse:
    """Undo of `/tasks/drop`. `X-Task-Restored` says how many came back."""
    with session(request) as c:
        try:
            n = tasks_ops.restore_tasks(c.db, _id_list(form.get("ids", "") or ""), now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/", str(exc), "error")
        resp = redirect(c, "/", f"Restored {n} {'task' if n == 1 else 'tasks'}.")
        resp.headers["X-Task-Restored"] = str(n)
        return resp


@router.post("/tasks/{task_id}/due")
def set_due(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    """The user's own due-date change (the assistant's approved move): direct, no model. `X-Task-Due` on success."""
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        try:
            day = (form.get("due_date") or "").strip()
            changed = tasks_ops.set_due_date(c.db, task_id, day, now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, target, str(exc), "error")
        resp = redirect(c, target, f"Due date set to {day}." if changed else f"Already due {day}.")
        resp.headers["X-Task-Due"] = day
        return resp


@router.post("/tasks/{task_id}/reschedule")
def reschedule(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        when = {"type": "relative_day", "days": 1, "part_of_day": "morning"} if form.get("when") == "tomorrow" else None
        try:
            res = tasks_ops.propose_reschedule(c.db, task_id, now=c.now, tz=c.tz, when=when)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/", str(exc), "error")
        if not res.proposal_ids:
            return redirect(c, "/", "No new slot was found this week. Nothing was changed.")
        return redirect(
            c,
            f"/capture?batch={res.batch_id}",
            "This is a proposal. Nothing moves until you accept it.",
            notices=[f"No room found for: {t}" for t in res.unplaced],
        )


@router.post("/instances/{instance_id}/snooze")
def snooze(instance_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        try:
            res = tasks_ops.snooze(c.db, instance_id, form.get("option", ""), now=c.now, tz=c.tz)
        except ValueError as exc:
            return redirect(c, target, str(exc), "error")
        if not res.ok:
            return redirect(c, target, "That reminder can no longer be snoozed.", "error")
        return redirect(c, target, res.message or "Snoozed.")


@router.post("/instances/{instance_id}/ack")
def acknowledge(instance_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        ok = tasks_ops.acknowledge_instance(c.db, instance_id, now=c.now)
        return redirect(c, target, "Noted." if ok else "That reminder was already handled.")
