"""Shared web plumbing: application context, per-request session, rendering, redirects and form reading."""

from __future__ import annotations

import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import jinja2
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.config import LLMSettings, Settings
from momentum.daemon import tick as daemon_tick
from momentum.db import connection
from momentum.interfaces import LLM, Clock
from momentum.services import appearance, context
from momentum.timeutil.zones import utc_to_local
from momentum.web import copy as web_copy
from momentum.web.security import csrf_token

__all__ = [
    "MAX_FIELD_CHARS",
    "AppContext",
    "FormData",
    "Req",
    "form_fields",
    "redirect",
    "render",
    "safe_next",
    "session",
    "to_int",
]

NAV = (
    ("/", "Today"),
    ("/capture", "Capture"),
    ("/plan", "Plan"),
    ("/goals", "Goals"),
    ("/habits", "Habits"),
    ("/reminders", "Reminders"),
    ("/review", "Review"),
    ("/balance", "Balance"),
    ("/context", "Context"),
    ("/settings", "Settings"),
    ("/doctor", "Doctor"),
)
MAX_FLASH = 200
HERE = Path(__file__).resolve().parent

_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(HERE / "templates"),
    autoescape=jinja2.select_autoescape(["html"], default_for_string=True, default=True),
    undefined=jinja2.StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass
class AppContext:
    """Process-wide settings of one app instance. Tests may replace `llm`, `llm_settings` and `dnd_probe`."""

    db_path: Path
    clock: Clock
    port: int
    default_tz: str
    backups_dir: Path
    llm: LLM | None = None
    llm_settings: LLMSettings | Any | None = None
    dnd_probe: Callable[[], bool | None] = lambda: None
    flash: dict[str, dict[str, Any]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    swept_on: str | None = None
    probe_gap_s: float = 1.0
    config_problem: str | None = None
    region: str = "US"
    notifiers: Callable[[], list[Any]] | None = None
    """Builds the notifier chain for the Settings test button (tests pass a CaptureNotifier; None = desktop)."""
    balance_readers: Any = None
    """The Balance page's optional sources (`momentum.balance.service.Readers`). None = the real read-only adapters."""
    desktop_probe: Callable[[], str | None] | None = None
    """Why desktop notifications cannot work here (None = nothing in the way). Tests replace it."""

    def put_flash(self, kind: str, text: str, **extra: Any) -> str:
        token = secrets.token_urlsafe(9)
        with self.lock:
            while len(self.flash) >= MAX_FLASH:
                self.flash.pop(next(iter(self.flash)))
            self.flash[token] = {"kind": kind, "text": text, **extra}
        return token

    def pop_flash(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        with self.lock:
            return self.flash.pop(token, None)


@dataclass
class Req:
    """What a route needs: the open connection, the clock reading, the zone and the owner's settings."""

    request: Request
    app: AppContext
    db: sqlite3.Connection
    now: datetime
    tz: str

    @property
    def settings(self) -> Settings:
        return context.get_settings(self.db)

    @property
    def today(self) -> date:
        return utc_to_local(self.now, self.tz).date()

    @property
    def flash(self) -> dict[str, Any] | None:
        return self.app.pop_flash(self.request.query_params.get("flash"))


@contextmanager
def session(request: Request) -> Iterator[Req]:
    """One connection per request, opened and closed in the thread that serves it."""
    app: AppContext = request.app.state.ctx
    db = connection.connect(app.db_path)
    try:
        now = app.clock.now_utc()
        yield Req(request, app, db, now, context.get_current_tz(db, app.default_tz))
    finally:
        db.close()


MAX_FIELD_CHARS = 10_000
"""One text field of a form: longer than this is refused with a 422 that names the limit."""
_SAFE_NAME = re.compile(r"\w{1,40}")


async def form_fields(request: Request) -> dict[str, str]:
    """Text fields of a submitted form (files are read separately). Values are always `str`."""
    form = await request.form()
    fields = {k: v for k, v in form.multi_items() if isinstance(v, str)}
    for key, value in fields.items():
        if len(value) > MAX_FIELD_CHARS:
            name = f"The “{key}” field" if _SAFE_NAME.fullmatch(key) else "A field"
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{name} is too long ({len(value):,} characters; the limit is {MAX_FIELD_CHARS:,}). "
                    "Shorten it and try again."
                ),
            )
    return fields


FormData = Annotated[dict[str, str], Depends(form_fields)]


def to_int(value: str | None) -> int | None:
    """A whole number from a form field, or None when blank. Raises ValueError for anything else."""
    text = (value or "").strip()
    if not text:
        return None
    if not text.lstrip("-").isdigit():
        raise ValueError(f"{text[:20]!r} is not a whole number")
    return int(text)


def safe_next(target: str | None, default: str = "/capture") -> str:
    """Only same-site relative paths may be redirected to."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return default
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):  # URL parsers drop tab, CR and LF: "/<tab>/x" is "//x"
        return default
    return target


def redirect(c: Req, url: str, text: str | None = None, kind: str = "info", **extra: Any) -> RedirectResponse:
    """303 to `url` (PRG). A message or extra data travels in the app's short-lived flash store."""
    if text is not None or extra:
        parts = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(parts.query) if k != "flash"]
        query.append(("flash", c.app.put_flash(kind, text or "", **extra)))
        url = urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))
    return RedirectResponse(url, status_code=303)


def render(c: Req, template: str, title: str, status: int = 200, **ctx: Any) -> HTMLResponse:
    nav_path = c.request.url.path
    page = _env.get_template(template).render(
        title=title,
        nav=[(href, label, href == nav_path or (href != "/" and nav_path.startswith(href))) for href, label in NAV],
        csrf_token=csrf_token(c.request),
        ui=appearance.get(c.db),
        daemon_down=daemon_tick.daemon_down(c.db, c.app.clock),
        copy=web_copy.COPY,
        flash=ctx.pop("flash", None),
        **ctx,
    )
    return HTMLResponse(page, status_code=status)
