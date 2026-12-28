"""Goals and projects, with decompose proposals labelled 'suggested'."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from momentum.services import goals_progress, plan
from momentum.web import queries
from momentum.web.core import FormData, redirect, render, session
from momentum.web.routes.common import crisis_page, get_llm

router = APIRouter()
WOOP = ("wish", "outcome", "obstacle", "plan")


@router.get("/goals", response_class=HTMLResponse)
def goals_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        facts = {
            g.goal_id: {
                "lines": goals_progress.fact_lines(g),
                "next": {p.project_id: p.next_action for p in g.projects},
            }
            for g in goals_progress.goal_progress(c.db, now=c.now, tz=c.tz, settings=c.settings)
        }
        return render(
            c,
            "goals.html",
            "Goals",
            flash=flash,
            goals=queries.goal_tree(
                c.db, None if request.query_params.get("all") == "1" else queries.TASKS_PER_PROJECT
            ),
            facts=facts,
            needs_more=(flash or {}).get("needs_more", []),
        )


@router.post("/goals/{goal_id}/decompose")
def decompose(goal_id: int, request: Request, form: FormData) -> Any:
    with session(request) as c:
        woop = {k: form[k].strip()[:300] for k in WOOP if form.get(k, "").strip()}
        try:
            out = plan.decompose_goal(
                c.db,
                goal_id,
                now=c.now,
                tz=c.tz,
                llm=get_llm(c),
                woop=woop or None,
                settings=c.settings,
                region=c.app.region,
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="No such goal.") from None
        if out.status == "crisis":
            return crisis_page(c, out.message or "")
        if out.status != "ok":
            return redirect(
                c, "/goals", out.message or "Could not suggest steps right now. Nothing was changed.", "error"
            )
        if out.needs_more:
            return redirect(c, "/goals", "Nothing was created yet.", needs_more=out.needs_more)
        return redirect(c, f"/capture?batch={out.batch_id}", "Suggested projects and steps. Accept only what fits.")
