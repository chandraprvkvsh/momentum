"""The FastAPI app factory. Bound to 127.0.0.1 by `serve`; every request passes the security middleware first."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from momentum import paths
from momentum.clock import SystemClock
from momentum.config import ConfigError, LLMSettings, load_llm_settings
from momentum.daemon import dnd
from momentum.db import connection, migrate
from momentum.interfaces import LLM, Clock
from momentum.llm.client import LLMClient, db_recorder
from momentum.services import calendar_import
from momentum.timeutil.zones import current_zone
from momentum.web.bodycap import BodyCap
from momentum.web.core import HERE, AppContext
from momentum.web.routes import (
    bottlenecks,
    calendar,
    capture,
    context,
    doctor,
    goals,
    habits,
    plan,
    reminders,
    review,
    settings,
    today,
    voice,
)
from momentum.web.security import SecurityMiddleware, csrf_guard

__all__ = ["DEFAULT_PORT", "create_app"]

DEFAULT_PORT = 8765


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
    boot = connection.connect(target)
    try:
        migrate.migrate(boot, backups_dir=backups)
    finally:
        boot.close()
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
    ctx.config_problem = problem
    app = FastAPI(
        title="Momentum",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(csrf_guard)],
    )
    app.state.ctx = ctx
    app.add_middleware(BodyCap, rules={"/calendar/import": calendar_import.MAX_BODY})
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
        bottlenecks,
        context,
        settings,
        doctor,
        voice,
    ):
        app.include_router(module.router)

    @app.exception_handler(StarletteHTTPException)
    async def plain_errors(_: Request, exc: StarletteHTTPException) -> PlainTextResponse:
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    return app
