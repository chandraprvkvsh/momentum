"""The FastAPI app factory. Bound to 127.0.0.1 by `serve`; every request passes the security middleware first."""

from __future__ import annotations

import contextlib
import errno
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from momentum import paths
from momentum.clock import SystemClock
from momentum.config import ConfigError, LLMSettings, load_llm_settings, load_region, load_settings
from momentum.daemon import dnd
from momentum.db import connection, migrate, startup
from momentum.interfaces import LLM, Clock
from momentum.llm.client import LLMClient, db_recorder
from momentum.services import calendar_import
from momentum.services import context as context_service
from momentum.timeutil.zones import current_zone
from momentum.web.bodycap import BodyCap
from momentum.web.core import HERE, AppContext, render, session
from momentum.web.routes import (
    appearance,
    balance,
    bottlenecks,
    calendar,
    capture,
    context,
    doctor,
    goals,
    habits,
    notifications,
    plan,
    reminders,
    review,
    settings,
    task_edit,
    today,
    voice,
)
from momentum.web.security import SecurityMiddleware, csrf_guard

__all__ = ["DEFAULT_PORT", "create_app"]

DEFAULT_PORT = 8765
log = logging.getLogger(__name__)

_GENERIC = {
    404: "That page does not exist.",
    405: "That action is not available on this page.",
}
_TITLES = {
    403: "Not allowed",
    404: "Page not found",
    405: "Not available",
    422: "Please check the form",
    503: "Could not save",
}
DEFAULT_BODY_CAP = 256 * 1024
BODY_RULES = {
    "/calendar/import": calendar_import.MAX_BODY,
    "/settings/import": 64 * 1024 * 1024 + 256 * 1024,
    "/voice": 5 * 1024 * 1024 + 64 * 1024,
}
"""Largest request body per path. Every other POST is a small form: 256 KiB, then a 413 that names the limit."""
_CANNOT_SAVE = (
    "Your change could not be saved: the disk may be full, or the data folder may be read-only. "
    "Free some space (or fix the folder's permissions) and try again. Nothing you saved before has been lost."
)
_WRITE_FAILURES = ("disk is full", "disk i/o error", "readonly database", "read-only")
"""SQLite's wording for a write that cannot reach the disk. Anything else (a real bug) is not disguised."""


def wants_html_page(request: Request) -> bool:
    """True for a browser navigation: it accepts HTML, is not an htmx request and does not prefer JSON.

    API clients, htmx calls and anything that sends no Accept header (or `*/*`) keep the plain-text answer.
    """
    if request.headers.get("hx-request"):
        return False
    html_q, json_q = 0.0, 0.0
    for part in request.headers.get("accept", "").split(","):
        media, _, params = part.strip().partition(";")
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if media.strip().lower() == "text/html":
            html_q = max(html_q, quality)
        elif media.strip().lower() in ("application/json", "text/json") or media.strip().lower().endswith("+json"):
            json_q = max(json_q, quality)
    return html_q > 0 and html_q >= json_q


def _message(exc: StarletteHTTPException) -> str:
    if exc.status_code in _GENERIC and str(exc.detail) in ("Not Found", "Method Not Allowed"):
        return _GENERIC[exc.status_code]
    return str(exc.detail) or "Something went wrong."


def error_page(request: Request, exc: StarletteHTTPException) -> Response:
    """The HTML page for a browser; plain text for everything else, and whenever the page itself cannot be drawn.

    The request path is never put in the page, only a fixed or route-supplied sentence (escaped by the template).
    """
    plain = PlainTextResponse(str(exc.detail), status_code=exc.status_code, headers=exc.headers)
    if not wants_html_page(request):
        return plain
    try:
        with session(request) as c:
            page: HTMLResponse = render(
                c, "error.html", _TITLES.get(exc.status_code, "Something went wrong"),
                status=exc.status_code, message=_message(exc),
            )  # fmt: skip
    except Exception:
        log.exception("the error page could not be drawn; sent plain text")
        return plain
    if exc.headers:
        page.headers.update(exc.headers)
    return page


def _build_llm(db_path: Path, llm_settings: LLMSettings | None) -> LLM | None:
    if llm_settings is None or not llm_settings.base_url or not llm_settings.model:
        return None
    local = threading.local()

    def conn() -> sqlite3.Connection:
        if getattr(local, "db", None) is None:
            local.db = connection.connect(db_path)
        db: sqlite3.Connection = local.db
        return db

    return LLMClient.from_settings(llm_settings, recorder=db_recorder(conn))


def create_app(
    *,
    db_path: Path | None = None,
    clock: Clock | None = None,
    llm: LLM | None = None,
    port: int = DEFAULT_PORT,
    default_tz: str | None = None,
    dnd_probe: Callable[[], bool | None] | None = None,
    backups_dir: Path | None = None,
    llm_settings: LLMSettings | None = None,
) -> FastAPI:
    """Create the app. Tests pass a FakeClock, a client for the fake LLM server and a stub Do Not Disturb probe."""
    target = db_path or paths.db_path()
    backups = backups_dir or paths.backups_dir()
    problem: str | None = None
    if llm_settings is None:
        try:
            llm_settings = load_llm_settings()
        except ConfigError as exc:
            llm_settings, problem = LLMSettings(), str(exc)
    if llm is None:
        llm = _build_llm(target, llm_settings)
    startup.check_database(target, backups=backups)
    try:
        boot = connection.connect(target)
        try:
            migrate.migrate(boot, backups_dir=backups)
            with contextlib.suppress(ConfigError):  # a broken config.toml is reported elsewhere
                context_service.unify_quiet_hours(boot, load_settings(), now=(clock or SystemClock()).now_utc())
        finally:
            boot.close()
    except sqlite3.DatabaseError as exc:
        raise startup.explain_open_error(exc, target, backups=backups) from exc
    ctx = AppContext(
        db_path=target,
        clock=clock or SystemClock(),
        port=port,
        default_tz=default_tz or current_zone(),
        backups_dir=backups,
        llm=llm,
        llm_settings=llm_settings,
        dnd_probe=dnd_probe or dnd.dnd_active,
    )
    try:
        ctx.region = load_region()
    except ConfigError as exc:
        problem = problem or str(exc)
    ctx.config_problem = problem
    app = FastAPI(
        title="Momentum",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(csrf_guard)],
    )
    app.state.ctx = ctx
    app.add_middleware(BodyCap, rules=BODY_RULES, default=DEFAULT_BODY_CAP, say_limit=True)
    app.add_middleware(SecurityMiddleware, port=port)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    for module in (
        today,
        capture,
        plan,
        goals,
        habits,
        calendar,
        reminders,
        review,
        balance,
        bottlenecks,
        context,
        settings,
        appearance,
        notifications,
        doctor,
        voice,
        task_edit,
    ):
        app.include_router(module.router)

    @app.exception_handler(sqlite3.OperationalError)
    async def cannot_save(request: Request, exc: sqlite3.OperationalError) -> Response:
        if not any(text in str(exc).lower() for text in _WRITE_FAILURES):
            raise exc
        log.error("a write could not reach the disk: %s", exc)
        return await run_in_threadpool(error_page, request, StarletteHTTPException(503, _CANNOT_SAVE))

    @app.exception_handler(OSError)
    async def cannot_write(request: Request, exc: OSError) -> Response:
        if exc.errno not in (errno.ENOSPC, errno.EROFS, errno.EDQUOT):
            raise exc
        log.error("a file could not be written: %s", exc)
        return await run_in_threadpool(error_page, request, StarletteHTTPException(503, _CANNOT_SAVE))

    @app.exception_handler(OverflowError)
    async def too_large(request: Request, exc: OverflowError) -> Response:
        """A number past what SQLite or a date can hold (an id in a URL, a form field): the caller's mistake."""
        log.warning("a number in a request was out of range: %s", exc)
        return await run_in_threadpool(error_page, request, StarletteHTTPException(422, "That number is too large."))

    @app.exception_handler(StarletteHTTPException)
    async def plain_errors(request: Request, exc: StarletteHTTPException) -> Response:
        return await run_in_threadpool(error_page, request, exc)  # the page reads the database

    return app
