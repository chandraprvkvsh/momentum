"""Helpers shared by route modules."""

from __future__ import annotations

import re

from fastapi.responses import HTMLResponse, RedirectResponse

from momentum.interfaces import LLM
from momentum.services.capture import CaptureOutcome
from momentum.web.core import Req, redirect, render
from momentum.web.offline import OfflineLLM

_BRACKETS = re.compile(r"\s*\[[^\]]*\]")


def get_llm(c: Req) -> LLM:
    return c.app.llm or OfflineLLM()


def crisis_page(c: Req, message: str) -> HTMLResponse:
    """Fixed supportive copy only. The user's text is never shown again."""
    return render(c, "held.html", "Support", message=message)


def outcome_response(c: Req, out: CaptureOutcome, *, retry_allowed: bool = True) -> HTMLResponse | RedirectResponse:
    """Shared by capture, retry and context intake: held, failed, or on to the proposals."""
    if out.status == "safety_hold":
        return crisis_page(c, out.message or "")
    if out.status == "failed":
        message = _BRACKETS.sub("", out.message or "").strip()
        return render(
            c,
            "capture_failed.html",
            "Saved",
            message=message,
            actions=out.actions if retry_allowed else (),
            capture_id=out.capture_id,
            no_endpoint=c.app.llm is None,
        )
    notices = [*out.notices]
    if out.flag_notice:
        notices.append(out.flag_notice)
    if out.is_paste:
        notices.append("This looked like pasted or long text, so Accept all stays off until you check each item.")
    notices.extend(out.questions)
    if out.batch_id and out.proposal_ids:
        return redirect(c, f"/capture?batch={out.batch_id}", "Saved. Review the items below.", notices=notices)
    return redirect(c, "/capture", "Saved. Nothing to propose from that text.", notices=notices)
