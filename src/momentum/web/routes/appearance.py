"""Settings > Appearance, and `/theme.css`, the per-person accent stylesheet (same origin, so the CSP stays strict)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from momentum.services import appearance
from momentum.web.core import FormData, Req, redirect, render, session

router = APIRouter()

SHORTCUTS = (
    ("c", "Capture"),
    ("g then t", "Today"),
    ("g then c", "Capture"),
    ("g then p", "Plan"),
    ("g then g", "Goals"),
    ("g then h", "Habits"),
    ("g then r", "Reminders"),
    ("g then v", "Review"),
    ("g then x", "Context"),
    ("g then s", "Settings"),
    ("?", "This list"),
)


@router.get("/theme.css")
def theme_css(request: Request) -> Response:
    """Accent variables from the saved choices. `ETag` + `no-cache`: the browser asks each time and gets a 304."""
    with session(request) as c:
        current = appearance.get(c.db)
    tag = appearance.etag(current)
    headers = {"ETag": tag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    return Response(appearance.css_text(current), media_type="text/css; charset=utf-8", headers=headers)


def _page(c: Req, *, form: dict[str, str] | None = None, error: appearance.FieldError | None = None) -> HTMLResponse:
    current = appearance.get(c.db)
    shown = {
        "theme": current.theme,
        "accent": "custom" if current.custom_accent else current.accent,
        "custom_accent": current.custom_accent,
        "density": current.density,
        "text_size": current.text_size,
        "reduced_motion": "on" if current.reduced_motion else "",
        "shortcuts": "on" if current.shortcuts else "",
    }
    if form is not None:  # a refused submit: show what was typed, with unchecked boxes empty
        shown = {**shown, "reduced_motion": "", "shortcuts": "", **form}
    labels = dict(appearance.CARDS)
    return render(
        c,
        "appearance.html",
        "Appearance",
        status=400 if error else 200,
        flash=c.flash,
        themes=appearance.THEMES,
        densities=appearance.DENSITIES,
        text_sizes=appearance.TEXT_SIZES,
        accents=[(k, v[0], v[1], v[2]) for k, v in appearance.ACCENTS.items()],
        form=shown,
        error=error,
        card_rows=[(cid, labels[cid], cid in current.card_hidden) for cid in current.card_order],
        shortcuts=SHORTCUTS,
    )


@router.get("/settings/appearance", response_class=HTMLResponse)
def appearance_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        return _page(c)


@router.post("/settings/appearance", response_model=None)
def save_appearance(request: Request, form: FormData) -> Any:
    with session(request) as c:
        try:
            appearance.save(c.db, form, now=c.now)
        except appearance.FieldError as exc:
            return _page(c, form=form, error=exc)  # the typed values stay in the form
        return redirect(c, "/settings/appearance", "Saved. The page now looks the way you chose.")


@router.post("/settings/appearance/cards", response_model=None)
def save_cards(request: Request, form: FormData) -> Any:
    with session(request) as c:
        try:
            appearance.save_cards(c.db, form.get("action", ""), form.get("card", ""), now=c.now)
        except appearance.FieldError as exc:
            return redirect(c, "/settings/appearance#cards", str(exc), "error")
        return redirect(c, "/settings/appearance#cards")


@router.post("/settings/appearance/reset")
def reset_appearance(request: Request) -> RedirectResponse:
    with session(request) as c:
        appearance.reset(c.db)
        return redirect(c, "/settings/appearance", "Appearance is back to the defaults.")
