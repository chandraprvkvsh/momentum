"""Balance: weekly counts against the owner's targets, protected-block suggestions, quick log, targets and consent.

Everything is a plain form post with redirect (works without JavaScript). Suggestions only ever become a proposal
after a confirm click, and a proposal only becomes a block when it is accepted on the Plan page.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from momentum import safety
from momentum.balance import core, service, store
from momentum.balance.model import AREA_LABEL, LOG_KINDS, METRICS
from momentum.balance.service import BalanceView, Readers
from momentum.web.core import FormData, Req, redirect, render, session, to_int
from momentum.web.routes.common import crisis_page

router = APIRouter()
KIND_LABEL = {
    "relationship": "Relationship time",
    "exercise": "Exercise",
    "sleep": "Sleep (a night)",
    "deep_work": "Deep work block",
    "rest": "Rest block",
}
LABEL_PRESETS = ("Date night", "Time together", "Call", "Walk", "Meal together")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _readers(c: Req) -> Readers | None:
    got = c.app.balance_readers
    return got if isinstance(got, Readers) else None


def _view(c: Req) -> BalanceView:
    return service.gather(c.db, now=c.now, tz=c.tz, settings=c.settings, readers=_readers(c))


def table_rows(view: BalanceView) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in view.rows:
        detail: list[str] = []
        if not r.available:
            detail.append(r.sentence.split(": ", 1)[1])
        else:
            if r.met:
                detail.append("reached")
            elif r.planned:
                detail.append(f"{r.planned} more planned")
            detail.append(f"{r.days_left} day{'' if r.days_left == 1 else 's'} left" if r.days_left else "week over")
            if r.note:
                detail.append(r.note)
        out.append(
            {
                "area": AREA_LABEL[r.area],
                "label": r.label,
                "count": f"{r.done} of {r.target}" if r.available else "not available",
                "available": r.available,
                "done": r.done or 0,
                "logged": r.logged,
                "target": r.target,
                "detail": ", ".join(detail),
                "sentence": r.sentence,
            }
        )
    return out


def _target_forms(view: BalanceView) -> list[dict[str, Any]]:
    return [
        {
            "metric": m.key,
            "label": m.label,
            "area": AREA_LABEL[m.area],
            "t": view.targets[m.key],
            "blocks": m.key in ("deep_work", "exercise", "quality_time", "rest"),
            "days": [(i, name, i in view.targets[m.key].weekdays) for i, name in enumerate(WEEKDAYS)],
            "keywords": ", ".join(view.targets[m.key].keywords),
        }
        for m in METRICS
    ]


@router.get("/balance", response_class=HTMLResponse)
def balance_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        view = _view(c)
        section = (flash or {}).get("section")
        return render(
            c,
            "balance.html",
            "Balance",
            flash=flash,
            view=view,
            table=table_rows(view),
            today=c.today.isoformat(),
            kinds=[(k, KIND_LABEL[k]) for k in LOG_KINDS],
            kinds_by=KIND_LABEL,
            presets=LABEL_PRESETS,
            target_forms=_target_forms(view),
            first_run=store.is_first_run(c.db),
            late_work_line=core.late_work_line(view.late_work) if view.late_work is not None else None,
            late_work_on=view.late_work is not None,
            open_targets=section == "targets",
            open_sources=section == "sources",
        )


@router.get("/api/balance")
def balance_json(request: Request) -> JSONResponse:
    """Read-only JSON of the same facts. Same Host rule as every route; counts and sentences only."""
    with session(request) as c:
        return JSONResponse(service.to_json(_view(c)))


def _back(c: Req, text: str, kind: str = "info", section: str | None = None) -> RedirectResponse:
    """Back to the page. After a refused save, `section` makes that collapsed part open so the problem is in view."""
    if section is not None and kind == "error":
        return redirect(c, "/balance", text, kind, section=section)
    return redirect(c, "/balance", text, kind)


@router.post("/balance/log")
def add_log(request: Request, form: FormData) -> Any:
    with session(request) as c:
        kind = form.get("kind", "")
        try:
            if kind == "sleep":
                raw = (form.get("hours") or "").strip().replace(",", ".")
                try:
                    minutes = round(float(raw) * 60) if raw else None
                except (ValueError, OverflowError):  # "inf", "1e400"
                    raise store.StoreError("Enter hours as a number, for example 7.5.") from None
            else:
                minutes = to_int(form.get("minutes"))
            label = form.get("label", "")
            if kind == "relationship" and safety.detect_crisis(label).hit:
                return crisis_page(c, safety.crisis_copy(c.app.region).text)  # nothing is stored
            entry_id = store.add_log(
                c.db,
                kind=kind,
                local_date=form.get("date", ""),
                minutes=minutes,
                label=label,
                today=c.today,
                now_s=int(c.now.timestamp()),
            )
        except (store.StoreError, ValueError) as exc:
            return _back(c, str(exc), "error")
        resp = _back(c, "Saved.")
        resp.headers["X-Balance-Log-Id"] = str(int(entry_id))  # for the assistant's typed log (wave 12b F10)
        return resp


@router.post("/balance/log/{entry_id}/delete")
def delete_log(entry_id: int, request: Request) -> RedirectResponse:
    with session(request) as c:
        ok = store.delete_log(c.db, entry_id)
        return _back(c, "Removed." if ok else "That entry was already gone.")


@router.post("/balance/late-work")
def late_work(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        on = form.get("late_work") == "on"
        store.set_late_work(c.db, on, now_s=int(c.now.timestamp()))
        return _back(c, "The late-night work line is on." if on else "The late-night work line is off.")


@router.post("/balance/targets")
def save_targets(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        current = store.load_targets(c.db)
        try:
            new = {}
            for m in METRICS:
                key = m.key
                target = to_int(form.get(f"target_{key}"))
                if target is None:
                    raise store.StoreError(f"Enter a target for {m.label.lower()} (0 means not tracked).")
                t = replace(current[key], target=target)
                if f"ws_{key}" in form:
                    block = to_int(form.get(f"bm_{key}"))
                    t = replace(
                        t,
                        window_start=form.get(f"ws_{key}", ""),
                        window_end=form.get(f"we_{key}", ""),
                        block_min=block if block is not None else t.block_min,
                        weekdays=tuple(d for d in range(7) if form.get(f"wd_{key}_{d}") == "on"),
                        keywords=store.clean_keywords(form.get(f"kw_{key}", "")),
                    )
                new[key] = t
            raw_hours = (form.get("sleep_hours") or "").strip().replace(",", ".")
            try:
                hours = float(raw_hours) if raw_hours else None
            except ValueError:
                raise store.StoreError("Enter your sleep target in hours, for example 7.5.") from None
            if hours is not None and not 3 <= hours <= 14:
                raise store.StoreError("Your sleep target is between 3 and 14 hours.")
            now_s = int(c.now.timestamp())
            store.save_targets(c.db, new, now_s=now_s)
            if hours is not None:
                store.set_sleep_min_hours(c.db, hours, now_s=now_s)
        except (store.StoreError, ValueError) as exc:
            return _back(c, str(exc), "error", "targets")
        return _back(c, "Targets saved.")


@router.post("/balance/sources")
def save_sources(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        now_s = int(c.now.timestamp())
        try:
            store.save_source_config(
                c.db,
                store.SourceConfig(
                    form.get("work_url", "").strip(),
                    form.get("work_token_file", "").strip(),
                    form.get("vitalis_path", "").strip(),
                ),
                now_s=now_s,
            )
            for source in store.CONSENT_SOURCES:
                store.set_consent(c.db, source, form.get(f"consent_{source}") == "on", now_s=now_s)
        except store.StoreError as exc:
            return _back(c, str(exc), "error", "sources")
        return _back(c, "Sources saved.")


@router.post("/balance/suggest")
def confirm(request: Request, form: FormData) -> RedirectResponse:
    """The Confirm click: one ordinary time-block proposal, then on to the Plan page where it can be accepted."""
    with session(request) as c:
        try:
            batch = service.confirm_suggestion(
                c.db, key=form.get("key", ""), now=c.now, tz=c.tz, settings=c.settings, readers=_readers(c)
            )
        except service.ConfirmRefused as exc:
            return _back(c, str(exc), "error")
        return redirect(
            c, f"/plan?batch={batch}", "A proposal was created. It becomes a block only when you accept it."
        )
