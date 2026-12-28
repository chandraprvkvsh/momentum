"""Settings: quiet hours, caps, nudge budget, endpoint display (masked), export/import, data location, forget."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from momentum import paths
from momentum.services import calendar_import, context, export, proactive
from momentum.web import copy as web_copy
from momentum.web import views
from momentum.web.core import FormData, Req, redirect, render, session, to_int

router = APIRouter()
MAX_IMPORT_BYTES = 64 * 1024 * 1024
REPLACE_PHRASE = "replace everything"


def llm_summary(c: Req) -> dict[str, str]:
    s = c.app.llm_settings
    base_url = getattr(s, "base_url", None)
    return {
        "url": views.mask_url(base_url),
        "model": getattr(s, "model", None) or "not set",
        "key": "set (hidden)" if getattr(s, "api_key", None) else "not set",
    }


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        prefs = context.get_prefs(c.db)
        return render(
            c,
            "settings.html",
            "Settings",
            flash=c.flash,
            settings=c.settings,
            tz=c.tz,
            part_of_day=[(n, prefs.part_of_day_times[n]) for n in ("morning", "afternoon", "evening")],
            proactive_mode=proactive.get_mode(c.db),
            daily_plan_notify=proactive.get_daily_plan_notify(c.db),
            preferences=context.describe_preferences(c.db),
            imported=calendar_import.imported_count(c.db),
            llm=llm_summary(c),
            db_path=c.app.db_path,
            backups_dir=c.app.backups_dir,
            config_dir=paths.config_dir(),
        )


def _saved(c: Req, action: Any) -> RedirectResponse:
    try:
        action()
    except ValueError as exc:
        return redirect(c, "/settings", str(exc), "error")
    return redirect(c, "/settings", "Saved.")


@router.post("/settings/quiet")
def quiet(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        return _saved(
            c, lambda: context.set_quiet_hours(c.db, form.get("quiet_start", ""), form.get("quiet_end", ""), now=c.now)
        )


@router.post("/settings/cap")
def cap(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:

        def go() -> None:
            minutes = to_int(form.get("load_cap_min"))
            if minutes is None:
                raise ValueError("Enter a number of minutes.")
            context.set_load_cap(c.db, minutes, now=c.now)

        return _saved(c, go)


@router.post("/settings/budget")
def budget(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:

        def go() -> None:
            value = to_int(form.get("budget"))
            if value is None:
                raise ValueError("Enter a number of nudges per day.")
            context.set_nudge_budget(c.db, value, now=c.now)

        return _saved(c, go)


@router.post("/settings/timezone")
def timezone(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        return _saved(c, lambda: context.set_current_tz(c.db, form.get("tz", "").strip(), now=c.now))


@router.post("/settings/proactive")
def proactive_choices(request: Request, form: FormData) -> RedirectResponse:
    """Suggested adjustments: off, in the app only, or with one desktop notification; plus the optional daily plan."""
    with session(request) as c:

        def go() -> None:
            proactive.set_mode(
                c.db, form.get("mode", ""), now=c.now
            )  # an unknown choice raises before anything is saved
            proactive.set_daily_plan_notify(c.db, form.get("daily_plan") == "on", now=c.now)

        return _saved(c, go)


@router.post("/settings/part-of-day")
def part_of_day(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        mapping: dict[str, str] = {k: form[k] for k in ("morning", "afternoon", "evening") if k in form}
        return _saved(c, lambda: context.set_part_of_day(c.db, mapping, now=c.now))


# ------------------------------------------------------------------ export and import


def _attachment(name: str, media: str, body: str) -> Response:
    return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/settings/export/json")
def export_json(request: Request) -> Response:
    with session(request) as c:
        data = export.export_data(c.db, now=c.now)
        stamp = c.today.isoformat()
        return _attachment(
            f"momentum-{stamp}.json", "application/json", json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        )


@router.post("/settings/export/markdown")
def export_markdown(request: Request) -> Response:
    with session(request) as c:
        return _attachment(
            f"momentum-{c.today.isoformat()}.md",
            "text/markdown; charset=utf-8",
            export.markdown_text(c.db, now=c.now),
        )


@router.post("/settings/import")
def import_file(
    request: Request, file: Annotated[UploadFile | None, File()] = None, *, form: FormData
) -> RedirectResponse:
    with session(request) as c:
        if file is None or not file.filename:
            return redirect(c, "/settings", "Choose an export file first.", "error")
        raw = file.file.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            return redirect(c, "/settings", "The export file is too large.", "error")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            return redirect(c, "/settings", "The file is not valid JSON.", "error")
        if not isinstance(data, dict):
            return redirect(c, "/settings", "The export file must hold a JSON object.", "error")
        replace = form.get("replace_confirm", "").strip() == REPLACE_PHRASE
        try:
            written = export.import_data(c.db, data, now=c.now, replace=replace)
        except export.ExportError as exc:
            return redirect(c, "/settings", str(exc), "error")
        return redirect(c, "/settings", f"Imported {written} rows.")


@router.post("/settings/forget")
def forget(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        if form.get("confirm", "").strip() != web_copy.COPY["forget_phrase"]:
            return redirect(c, "/settings", web_copy.COPY["forget_wrong"], "error")
        version = int(c.db.execute("PRAGMA user_version").fetchone()[0])
        empty = {"format": export.FORMAT, "schema_version": version, "tables": {}}
        export.import_data(c.db, empty, now=c.now, replace=True)
        with c.app.lock:
            c.app.flash.clear()
        c.app.swept_on = None
        return redirect(
            c,
            "/settings",
            f"Everything was erased. Backup copies in {c.app.backups_dir} were not touched; "
            "delete them yourself if you want them gone.",
        )
