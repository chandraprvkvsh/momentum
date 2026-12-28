"""Direct edits of one task field by the owner (wave 40): priority."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from momentum.services import priority as priority_ops
from momentum.web.core import FormData, redirect, safe_next, session

router = APIRouter()
_WORDS = {1: "high", 2: "normal", 3: "low"}


@router.post("/tasks/{task_id}/priority")
def set_priority(task_id: int, request: Request, form: FormData) -> RedirectResponse:
    """The user's own priority change (the assistant's approved one): direct, no model. `X-Task-Priority` on success."""
    with session(request) as c:
        target = safe_next(form.get("next"), "/")
        raw = (form.get("priority") or "").strip()
        if raw not in {"1", "2", "3"}:
            return redirect(c, target, "Priority is 1 (high), 2 (normal) or 3 (low).", "error")
        try:
            changed = priority_ops.set_priority(c.db, task_id, int(raw), now=c.now)
        except (ValueError, LookupError) as exc:
            return redirect(c, target, str(exc), "error")
        word = _WORDS[int(raw)]
        resp = redirect(c, target, f"Priority set to {word}." if changed else f"Priority was already {word}.")
        resp.headers["X-Task-Priority"] = raw
        return resp
