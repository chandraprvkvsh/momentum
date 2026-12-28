"""Standing context sections (versioned, secret-scanned) and availability windows."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.services import context
from momentum.web import views
from momentum.web.core import FormData, redirect, render, session, to_int
from momentum.web.routes.common import get_llm, outcome_response

router = APIRouter()


def _check_section(section: str) -> None:
    if section not in context.SECTIONS:
        raise HTTPException(status_code=404, detail="No such section.")


@router.get("/context", response_class=HTMLResponse)
def context_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        existing = {s.section: s for s in context.get_sections(c.db)}
        sections = []
        for name in context.SECTIONS:
            cur = existing.get(name)
            history = context.get_history(c.db, name) if cur else []
            sections.append(
                {
                    "section": name,
                    "label": views.SECTION_LABEL[name],
                    "body": cur.body if cur else "",
                    "version": cur.version if cur else 0,
                    "history": [h for h in reversed(history) if cur and h["version"] != cur.version][:10],
                }
            )
        windows = [
            {
                "day": views.WEEKDAYS[w["weekday"]],
                "start": w["start_local"],
                "end": w["end_local"],
                "kind": views.KIND_OPTIONS.get(w["kind"], w["kind"]),
            }
            for w in context.get_availability(c.db)
        ]
        return render(
            c,
            "context.html",
            "Context",
            flash=c.flash,
            sections=sections,
            windows=windows,
            weekdays=list(enumerate(views.WEEKDAYS)),
            kinds=list(views.KIND_OPTIONS.items()),
            preferences=context.describe_preferences(c.db),
            default_windows_label=context.DEFAULT_WINDOWS_LABEL,
        )


@router.post("/context/intake")
def intake(request: Request, form: FormData) -> Any:
    with session(request) as c:
        text = form.get("text", "")
        if not text.strip() or len(text) > 8000:
            return redirect(c, "/context", "Write something first (up to 8,000 characters).", "error")
        try:
            out = context.context_intake(c.db, text, "text", c.tz, c.now, get_llm(c), region=c.app.region)
        except ValueError as exc:
            return redirect(c, "/context", str(exc), "error")
        return outcome_response(c, out, retry_allowed=False)


@router.post("/context/structure")
def structure(request: Request) -> RedirectResponse:
    with session(request) as c:
        res = context.propose_structure(c.db, now=c.now)
        if res.status != "created" or res.batch_id is None:
            note = " Some were already applied or decided recently." if res.skipped else ""
            return redirect(c, "/context", "Nothing new to suggest from your notes." + note)
        return redirect(
            c,
            f"/capture?batch={res.batch_id}",
            f"Found {res.created} suggestions in your notes. Nothing is applied until you accept.",
        )


@router.post("/context/preferences/{key}/delete")
def preference_delete(key: str, request: Request) -> RedirectResponse:
    if key not in context.CLEARABLE:
        raise HTTPException(status_code=404, detail="No such preference.")
    with session(request) as c:
        context.clear_planning_preference(c.db, key, now=c.now)
        return redirect(c, "/context", "Preference removed.")


@router.post("/context/availability/add")
def availability_add(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        try:
            windows = _windows(c.db)
            windows.append(
                {
                    "weekday": to_int(form.get("weekday")),
                    "start": form.get("start", ""),
                    "end": form.get("end", ""),
                    "kind": form.get("kind", ""),
                    "tz": None,
                }
            )
            context.set_availability(c.db, windows, now=c.now)
        except ValueError:
            return redirect(
                c, "/context", "That window is not valid. Check the day and that it ends after it starts.", "error"
            )
        return redirect(c, "/context", "Window added.")


@router.post("/context/availability/use-defaults")
def availability_use_defaults(request: Request) -> RedirectResponse:
    with session(request) as c:
        context.use_default_windows(c.db, now=c.now)
        return redirect(c, "/context", "The default working hours are now your windows. Edit or remove any of them.")


@router.post("/context/availability/{index}/delete")
def availability_delete(index: int, request: Request) -> RedirectResponse:
    with session(request) as c:
        windows = _windows(c.db)
        if not 0 <= index < len(windows):
            return redirect(c, "/context", "That window no longer exists.", "error")
        del windows[index]
        context.set_availability(c.db, windows, now=c.now)
        return redirect(c, "/context", "Window removed.")


def _windows(db: Any) -> list[dict[str, Any]]:
    return [
        {"weekday": w["weekday"], "start": w["start_local"], "end": w["end_local"], "kind": w["kind"], "tz": w["tz"]}
        for w in context.get_availability(db)
    ]


@router.post("/context/{section}")
def save(section: str, request: Request, form: FormData) -> RedirectResponse:
    _check_section(section)
    with session(request) as c:
        try:
            saved = context.save_section(c.db, section, form.get("body", ""), now=c.now)
        except (context.SecretFound, ValueError) as exc:
            return redirect(c, "/context", str(exc), "error")
        return redirect(c, "/context", f"Saved as version {saved.version}.")


@router.post("/context/{section}/restore")
def restore(section: str, request: Request, form: FormData) -> RedirectResponse:
    _check_section(section)
    with session(request) as c:
        try:
            version = to_int(form.get("version"))
            if version is None:
                raise ValueError("Pick a version.")
            context.restore_version(c.db, section, version, now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/context", str(exc), "error")
        return redirect(c, "/context", "Restored.")


@router.post("/context/{section}/delete")
def delete(section: str, request: Request) -> RedirectResponse:
    _check_section(section)
    with session(request) as c:
        try:
            context.delete_section(c.db, section, now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/context", str(exc), "error")
        return redirect(c, "/context", "Deleted.")
