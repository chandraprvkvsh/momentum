"""Review: daily and weekly facts (counted by code), phrasing, suggestions as proposals."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from momentum.db import repo
from momentum.services import bottlenecks as sb
from momentum.services import reviews
from momentum.web import views
from momentum.web.core import FormData, Req, redirect, render, session
from momentum.web.routes.bottlenecks import bottleneck_context
from momentum.web.routes.common import crisis_page, get_llm

router = APIRouter()
REGION = "US"


def fact_rows(f: dict[str, Any]) -> list[tuple[str, str]]:
    """Plain facts. No scores, no streaks: counts and one ratio of estimate to actual time."""
    if not f.get("planned_count") and not f.get("done_count"):
        return []
    rows = [("Done", f"{f['done_count']} of {f['planned_count']} planned")]
    if f.get("slipped_count"):
        rows.append(("Time passed without being done", str(f["slipped_count"])))
    if f.get("carried_count"):
        rows.append(("Carried to another day", str(f["carried_count"])))
    if f.get("habit_expected_count"):
        rows.append(("Repeating items", f"{f['habit_done_count']} of {f['habit_expected_count']}"))
    rows.append(("Goals touched", str(f.get("goals_touched_count", 0))))
    rows.append(("Nudges sent", str(f.get("nudges_sent", 0))))
    if f.get("snooze_count"):
        rows.append(("Snoozes", str(f["snooze_count"])))
    if f.get("est_ratio"):
        rows.append(("Time taken compared with estimates", f"{f['est_ratio']} times"))
    return rows


def _weekly_view(c: Req, monday: str) -> dict[str, Any] | None:
    rows = repo.list_reviews(c.db, type="weekly", period_start=monday)
    if not rows:
        return None
    r = rows[0]
    facts = json.loads(r["facts_json"])
    link = repo.get_setting(c.db, f"review_batch:{r['id']}", None) or {}
    batch = views.batch_view(c.db, link["batch_id"]) if link.get("batch_id") else None
    return {
        "id": r["id"],
        "period": f"{r['period_start']} to {r['period_end']}",
        "rows": fact_rows(facts),
        "slipped": facts.get("slipped", []),
        "summary": r["summary"] or "",
        "status": r["status"],
        "batch": batch,
    }


@router.get("/review", response_class=HTMLResponse)
def review_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        daily = reviews.daily_review(c.db, day=c.today, now=c.now, tz=c.tz)
        monday = (c.today - timedelta(days=c.today.weekday())).isoformat()
        return render(
            c,
            "review.html",
            "Review",
            flash=flash,
            daily={"period": c.today.isoformat(), "rows": fact_rows(daily.facts), "summary": daily.summary or ""},
            weekly=_weekly_view(c, monday),
            bottlenecks=bottleneck_context(c, flash, limit=sb.REVIEW_LIMIT),
            here="/review",
        )


@router.post("/review/weekly")
def weekly(request: Request) -> Any:
    with session(request) as c:
        monday = c.today - timedelta(days=c.today.weekday())
        res = reviews.weekly_review(c.db, week_start=monday, now=c.now, tz=c.tz, llm=get_llm(c), region=REGION)
        if res.status == "crisis":
            return crisis_page(c, res.message or "")
        note = (
            "The assistant was not available, so this uses the plain summary." if res.used_fallback else "Review ready."
        )
        return redirect(c, "/review", note)


@router.post("/review/{review_id}/complete")
def complete(review_id: int, request: Request, form: FormData) -> Any:
    with session(request) as c:
        skipped = bool(form.get("skip"))
        reflection = (form.get("reflection") or "").strip() or None
        try:
            reviews.complete_review(c.db, review_id, now=c.now, reflection=reflection, skipped=skipped)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/review", str(exc), "error")
        return redirect(c, "/review", "Skipped." if skipped else "Saved.")
