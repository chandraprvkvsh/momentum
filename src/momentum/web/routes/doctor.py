"""Doctor: what is configured and running. The endpoint test runs only when the button is pressed."""

from __future__ import annotations

import stat
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum import __version__, doctor, paths
from momentum.config import redact
from momentum.daemon import tick as daemon_tick
from momentum.db import migrate
from momentum.services import proposals
from momentum.timeutil.zones import current_zone
from momentum.voice import doctor_check as voice_check
from momentum.voice import service as voice_service
from momentum.web import views
from momentum.web.core import Req, redirect, render, session
from momentum.web.routes.settings import llm_summary

router = APIRouter()


def _check(label: str, result: str, detail: str = "") -> dict[str, str]:
    return {"label": label, "result": result, "detail": detail}


def checks(c: Req) -> list[dict[str, str]]:
    version = int(c.db.execute("PRAGMA user_version").fetchone()[0])
    latest = migrate.latest_version()
    age = daemon_tick.heartbeat_age(c.db, c.app.clock)
    down = daemon_tick.daemon_down(c.db, c.app.clock)
    dnd = c.app.dnd_probe()
    llm = llm_summary(c)
    env_state = f"problem: {c.app.config_problem}" if c.app.config_problem else "readable"
    mode = ""
    if c.app.db_path.exists():
        mode = f"mode {stat.S_IMODE(c.app.db_path.stat().st_mode):04o}"
    unconfirmed = proposals.unconfirmed_llm_rows(c.db)
    settings = c.settings
    return [
        _check("App version", __version__),
        _check(
            "Schema version",
            f"{version} of {latest}",
            "up to date" if version == latest else "needs a restart to migrate",
        ),
        _check(
            "Reminder daemon",
            "not running" if down else "running",
            "no heartbeat yet" if age is None else f"last beat {int(age)} s ago",
        ),
        _check(
            "Do Not Disturb",
            {True: "on", False: "off", None: "unknown"}[dnd],
            "recorded with each reminder; never blocks one",
        ),
        _check("LLM endpoint", llm["url"], f"model {llm['model']}, key {llm['key']}"),
        _check("Endpoint settings file", env_state, str(paths.llm_env_file().name)),
        _check(
            "Confirm gate",
            f"{unconfirmed} unconfirmed rows",
            "rows created by the assistant without your accept; must be 0",
        ),
        voice_check(voice_service.service_for(c.request.app).transcriber),
        _check("Time zone", c.tz, f"system zone {current_zone()}"),
        _check(
            "Quiet hours",
            f"{settings.quiet_start} to {settings.quiet_end}",
            f"nudge budget {settings.nudge_budget} per day",
        ),
        _check("Data folder", str(paths.data_dir()), f"{c.app.db_path.name}, {mode}"),
    ]


@router.get("/doctor", response_class=HTMLResponse)
def doctor_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        probe = (flash or {}).get("probe", [])
        return render(c, "doctor.html", "Doctor", flash=flash, checks=checks(c), probe=probe)


@router.post("/doctor/probe")
def probe(request: Request) -> RedirectResponse:
    with session(request) as c:
        s: Any = c.app.llm_settings
        base_url = getattr(s, "base_url", None)
        if not base_url:
            return redirect(c, "/doctor", "No endpoint is set up. Set LLM_BASE_URL and LLM_MODEL first.", "error")
        key = getattr(s, "api_key", None)
        report = doctor.probe_llm(base_url, api_key=key, model=getattr(s, "model", None), gap_s=c.app.probe_gap_s)

        def clean(text: str) -> str:
            return views.mask_text(redact(text, [key]), base_url)

        rows = [
            ("Endpoint", views.mask_url(report.base_url)),
            ("Reachable", "yes" if report.reachable else "no"),
            ("Chat works", "yes" if report.chat_ok else "no"),
            ("Structured replies (json_schema)", "supported" if report.json_schema_ok else "not supported"),
            ("Usage reported", "yes" if report.usage_reported else "no"),
            ("Reasoning settings accepted", ", ".join(report.reasoning_accepted) or "none"),
            ("Latency of a tiny reply", f"{report.latency_ms} ms" if report.latency_ms is not None else "n/a"),
        ]
        if report.error:
            rows.append(("Error", clean(report.error)))
        return redirect(c, "/doctor", "Test finished.", probe=rows)
