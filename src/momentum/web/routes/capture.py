"""Capture, proposals (accept, edit, reject, chips, accept all) and manual add."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.db import repo
from momentum.services import capture, proposals, tasks_ops
from momentum.web import copy as web_copy
from momentum.web import views
from momentum.web.core import FormData, redirect, render, safe_next, session, to_int
from momentum.web.routes.common import get_llm, outcome_response

router = APIRouter()
_ID = re.compile(r"^\d+$")


@router.get("/capture", response_class=HTMLResponse)
def capture_page(request: Request) -> HTMLResponse:
    with session(request) as c:
        flash = c.flash
        batches = views.open_batches(c.db)
        highlight = request.query_params.get("batch", "")
        batches.sort(key=lambda b: b["batch_id"] != highlight)
        saved = [
            {"id": r["id"], "text": r["raw_text"][:160]}
            for r in repo.list_captures(c.db, status="failed")
            if capture.capture_status(r) != "safety_hold" and r["error"] != "non_english"
        ]
        here = "/capture" + (f"?batch={highlight}" if re.fullmatch(r"[0-9a-f]{32}", highlight) else "")
        return render(
            c,
            "capture.html",
            "Capture",
            flash=flash,
            notices=(flash or {}).get("notices", []),
            batches=batches,
            highlight=highlight,
            saved=saved,
            here=here,
        )


@router.post("/capture")
def capture_submit(request: Request, form: FormData) -> Any:
    with session(request) as c:
        text = form.get("text", "")
        source = form.get("source", "text")
        if not text.strip():  # too long is refused by submit_capture, with its own message
            return redirect(c, "/capture", web_copy.COPY["capture_empty"], "error")
        if source not in capture.SOURCES:
            source = "text"
        try:
            out = capture.submit_capture(c.db, text, source, c.tz, c.now, get_llm(c), region=c.app.region)
        except ValueError as exc:
            return redirect(c, "/capture", str(exc), "error")
        return outcome_response(c, out)


@router.post("/capture/{capture_id}/retry")
def capture_retry(capture_id: int, request: Request) -> Any:
    with session(request) as c:
        try:
            out = capture.retry_capture(c.db, capture_id, c.now, get_llm(c), region=c.app.region)
        except (ValueError, LookupError) as exc:
            return redirect(c, "/capture", str(exc), "error")
        return outcome_response(c, out)


@router.get("/capture/manual", response_class=HTMLResponse)
def manual_form(request: Request) -> HTMLResponse:
    with session(request) as c:
        prefill = ""
        raw = request.query_params.get("capture", "")
        if _ID.match(raw):
            row = repo.get_capture(c.db, int(raw))
            if row is not None and capture.capture_status(row) != "safety_hold":
                prefill = row["raw_text"][:200]
        return render(c, "manual.html", "Add a task", flash=c.flash, prefill=prefill)


@router.post("/capture/manual")
def manual_add(request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        try:
            minutes = to_int(form.get("estimate_min"))
            pri = to_int(form.get("priority"))
            if pri is not None and pri not in (1, 2, 3):
                raise ValueError("Priority must be 1, 2 or 3.")
            tid = tasks_ops.add_task_manually(
                c.db,
                form.get("title", ""),
                now=c.now,
                next_action=(form.get("next_action") or "").strip() or None,
                estimate_min=minutes,
                due_date=(form.get("due_date") or "").strip() or None,
                priority=pri if pri is not None else 2,
            )
        except ValueError as exc:
            return redirect(c, "/capture/manual", str(exc), "error")
        resp = redirect(c, "/", "Task added.")
        resp.headers["X-Task-Id"] = str(int(tid))  # the assistant's quick add reads the id from here (wave 12b F8)
        return resp


# ------------------------------------------------------------------ proposals


def _summary(res: proposals.AcceptResult) -> str:
    if res.skipped_duplicate:
        return "Skipped: it looked like a duplicate of a task you already have."
    made = sum(len(v) for v in res.created.values())
    return "Added." if made <= 1 else f"Added {made} items."


@router.post("/proposals/{proposal_id}/accept")
def accept(proposal_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"))
        try:
            prop = proposals.get_proposal(c.db, proposal_id)
            if prop is None:
                raise HTTPException(status_code=404, detail="No such proposal.")
            edits = views.edits_from_form(prop, form)
            res = proposals.accept(c.db, proposal_id, now=c.now, edits=edits or None)
        except (proposals.ProposalError, ValueError, LookupError) as exc:
            return redirect(c, target, str(exc), "error")
        return redirect(c, target, _summary(res))


@router.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"))
        ok = proposals.reject(c.db, proposal_id, now=c.now)
        return redirect(c, target, "Rejected. Nothing was created." if ok else "That proposal was already decided.")


@router.post("/proposals/{proposal_id}/answer")
def answer(proposal_id: int, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"))
        try:
            prop = proposals.get_proposal(c.db, proposal_id)
            if prop is None:
                raise HTTPException(status_code=404, detail="No such proposal.")
            question = next(
                (q for q in prop.payload.get("questions", []) if q.get("id") == form.get("question_id")), None
            )
            if question is None:
                raise ValueError("That question is not on this proposal.")
            chips = question.get("chips") or (
                capture.pod_chips(views.context_prefs(c.db)) if question.get("kind") == "part_of_day" else []
            )
            index = to_int(form.get("chip"))
            if index is None or not 0 <= index < len(chips):
                raise ValueError("That choice is not one of the offered answers.")
            capture.answer_chip(c.db, proposal_id, question["id"], chips[index]["value"], now=c.now)
        except (proposals.ProposalError, ValueError, LookupError) as exc:
            return redirect(c, target, str(exc), "error")
        return redirect(c, target, "Thanks. The item is updated.")


@router.post("/batches/{batch_id}/accept-all")
def accept_all(batch_id: str, request: Request, form: FormData) -> RedirectResponse:
    with session(request) as c:
        target = safe_next(form.get("next"))
        try:
            results = proposals.accept_all(c.db, batch_id, now=c.now)
        except (proposals.ProposalError, ValueError) as exc:
            return redirect(c, target, str(exc), "error")
        return redirect(c, target, f"Accepted {len(results)} items.")
