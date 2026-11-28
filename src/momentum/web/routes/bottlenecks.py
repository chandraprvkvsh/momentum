"""Bottlenecks: the section on Review, the card on Today, and the two POST-only buttons.

Opening a page only reads (`services.bottlenecks.detect`): no model call, no write. "Explain these" asks the model for
wording and "Create proposal" makes an ordinary proposal; both are explicit clicks behind the Origin and CSRF checks.
Nothing is applied here. Titles are user text and are only ever rendered through the escaping templates.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from momentum.llm import copy_rules
from momentum.services import bottlenecks as sb
from momentum.web.core import FormData, Req, redirect, safe_next, session, to_int
from momentum.web.routes.common import crisis_page, get_llm

router = APIRouter()

LABELS = {
    "repeat_slip": "A task that keeps slipping",
    "estimate_drift": "Estimates running long",
    "blocked_chain": "Items waiting on one task",
    "dependency_cycle": "Items waiting on each other",
    "dependency_inversion": "A date before its prerequisite",
    "overloaded_days": "Days that hold more than your daily cap",
    "stalled_project": "A project with no next step",
    "untouched_goal": "A goal with no recent activity",
    "deadline_risk": "Work that may not fit before its date",
}
ACTION_LABELS = {
    "shrink": "Make it smaller",
    "split": "Split in two",
    "defer": "Move to a later day",
    "drop": "Stop tracking",
    "ask_next_step": "Add a next step",
    "lighter_week": "Plan a lighter next week",
}
for _text in (*LABELS.values(), *ACTION_LABELS.values()):
    assert not copy_rules.lint(_text), _text  # noqa: S101 - fixed UI copy is linted at import


def _texts_from_flash(flash: dict[str, Any] | None) -> dict[str, str]:
    data = (flash or {}).get("explain")
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def bottleneck_context(c: Req, flash: dict[str, Any] | None, *, limit: int) -> dict[str, Any]:
    """What the template needs. A phrased text that came back through the flash store is checked again against the
    evidence as it is now; anything that fails shows the plain summary instead."""
    views = sb.detect(c.db, now=c.now, tz=c.tz, settings=c.settings)
    explained = _texts_from_flash(flash)
    cards: list[dict[str, Any]] = []
    for v in views[:limit]:
        cleaned = sb.clean_text(v, explained[v.key]) if v.key in explained else None
        phrased = cleaned is not None and cleaned != v.summary
        cards.append(
            {
                "key": v.key,
                "label": LABELS[v.code],
                "titles": list(v.titles),
                "text": cleaned or v.summary,
                "phrased": phrased,
                "rows": list(v.rows),
                "actions": [(a, ACTION_LABELS[a]) for a in v.actions_now],
            }
        )
    return {"cards": cards, "total": len(views), "shown": len(cards), "limit": limit}


@router.post("/bottlenecks/explain")
def explain(request: Request, form: FormData) -> Any:
    """The only place these pages call the model: an explicit click. The model only words what code found."""
    with session(request) as c:
        target = safe_next(form.get("next"), "/review")
        try:
            limit = to_int(form.get("limit")) or sb.EXPLAIN_LIMIT
        except ValueError:
            limit = sb.EXPLAIN_LIMIT
        limit = min(max(limit, 1), sb.EXPLAIN_LIMIT)
        if c.app.llm is None:
            return redirect(
                c, target, "No assistant endpoint is set up. The plain lines shown come from your own data."
            )
        out = sb.explain(c.db, now=c.now, tz=c.tz, llm=get_llm(c), settings=c.settings, limit=limit)
        if out.status == "crisis":
            return crisis_page(c, out.message or "")
        note = (
            "The assistant was not available, so the plain lines stay."
            if out.used_fallback
            else "Done. The numbers in each line come from your own data."
        )
        notices = [out.flag_notice] if out.flag_notice else []
        return redirect(c, target, note, explain=out.texts, notices=notices)


@router.post("/bottlenecks/proposal")
def create_proposal(request: Request, form: FormData) -> Any:
    """'Create proposal': an ordinary proposal card; nothing is applied."""
    with session(request) as c:
        target = safe_next(form.get("next"), "/review")
        try:
            res = sb.propose(c.db, form.get("key", ""), form.get("action", ""), now=c.now, tz=c.tz, settings=c.settings)
        except (LookupError, ValueError):
            return redirect(c, target, "That could not be turned into a proposal. Nothing was changed.", "error")
        text = (
            "That proposal is already waiting below. Nothing changes until you accept it."
            if res.existing
            else "This is a proposal. Nothing changes until you accept it."
        )
        notices = (
            ["A drop needs 3 slips and your own mark, so this is a smaller step instead."] if res.converted else []
        )
        return redirect(c, f"/capture?batch={res.batch_id}", text, notices=notices)
