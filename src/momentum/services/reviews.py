"""Daily and weekly reviews. Code computes every fact and number; the model only phrases the weekly summary.

The weekly summary and every `why` are validated against the facts (numbers must appear in them) by
`llm.validate`; anything that fails is replaced by a deterministic template. Suggestions become PROPOSALS
(origin `review`); nothing is changed until the user accepts one. `reviews` has UNIQUE(type, period_start), so a
period is reviewed once and reused.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import LLM
from momentum.llm import tasks as llm_tasks
from momentum.llm.validate import summary_from_facts
from momentum.planner import replan
from momentum.services import proposals, tasks_ops
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "ReviewResult",
    "complete_review",
    "daily_facts",
    "daily_review",
    "weekly_facts",
    "weekly_review",
]

MAX_REFLECTION = 4000


@dataclass(slots=True)
class ReviewResult:
    review_id: int
    type: str
    facts: dict[str, Any]
    summary: str | None
    status: str = "ok"
    """ok, or crisis (fixed copy shown, nothing stored but scrubbed facts)."""
    summary_replaced: bool = False
    used_fallback: bool = False
    proposal_ids: list[int] = field(default_factory=list)
    batch_id: str | None = None
    message: str | None = None
    flag_notice: str | None = None
    skipped_goal_suggestions: int = 0


def _midnight(day: date, tz: str) -> int:
    return int(local_to_utc(datetime.combine(day, time(0, 0)), tz).utc.timestamp())


def _facts(db: sqlite3.Connection, start: date, end: date, tz: str) -> dict[str, Any]:
    start_s, end_s = _midnight(start, tz), _midnight(end + timedelta(days=1), tz)
    first, last = start.isoformat(), end.isoformat()

    def in_range(seconds: int | None) -> bool:
        return seconds is not None and start_s <= seconds < end_s

    tasks = {r["id"]: r for r in repo.list_tasks(db)}
    done = {i for i, t in tasks.items() if t["status"] == "done" and in_range(t["completed_utc"])}
    planned = set(done)
    for b in repo.list_time_blocks(db):
        if b["kind"] == "task" and b["task_id"] in tasks and b["status"] != "cancelled" and in_range(b["start_utc"]):
            planned.add(b["task_id"])
    for i, t in tasks.items():
        if (
            t["due_date"]
            and first <= t["due_date"] <= last
            and t["status"] in ("active", "done")
            and t["recurrence_id"] is None
        ):
            planned.add(i)
    slipped: set[int] = set()
    carried: set[int] = set()
    for e in repo.list_rows(db, "task_events"):
        if e["event"] == "slipped":
            detail = json.loads(e["detail_json"]) if e["detail_json"] else {}
            if first <= str(detail.get("date", "")) <= last:
                slipped.add(e["task_id"])
        elif e["event"] == "carried" and in_range(e["created_utc"]):
            carried.add(e["task_id"])
    habit = db.execute(
        "SELECT i.status FROM reminder_instances i JOIN reminders r ON r.id=i.reminder_id"
        " WHERE r.recurrence_id IS NOT NULL"
        " AND substr(i.due_local,1,10) BETWEEN ? AND ? AND i.status<>'cancelled'",
        (first, last),
    ).fetchall()
    habit_done = sum(1 for h in habit if h[0] == "acknowledged")
    snoozes = int(
        db.execute(
            "SELECT COALESCE(sum(snooze_count),0) FROM reminder_instances WHERE substr(due_local,1,10) BETWEEN ? AND ?",
            (first, last),
        ).fetchone()[0]
    )
    touched_tasks = planned | slipped | carried
    goals_touched = 0
    untouched: list[dict[str, Any]] = []
    for g in repo.list_goals(db, status="active"):
        project_ids = {p["id"] for p in repo.list_projects(db, goal_id=g["id"])}
        if any(tasks[i]["project_id"] in project_ids for i in touched_tasks if i in tasks):
            goals_touched += 1
        else:
            untouched.append({"goal_id": g["id"], "title": g["statement"]})
    facts: dict[str, Any] = {
        "period_start": first,
        "period_end": last,
        "done_count": len(done) + habit_done,
        "planned_count": len(planned) + len(habit),
        "slipped_count": len(slipped),
        "carried_count": len(carried),
        "habit_expected_count": len(habit),
        "habit_done_count": habit_done,
        "goals_touched_count": goals_touched,
        "untouched_goal_count": len(untouched),
        "energy_signal_count": sum(
            1 for p in repo.list_rows(db, "proposals", where={"origin": "energy"}) if in_range(p["created_utc"])
        ),
        "nudges_sent": sum(
            1 for n in repo.list_rows(db, "notifications") if n["delivered_ok"] == 1 and in_range(n["created_utc"])
        ),
        "snooze_count": snoozes,
    }
    samples = [tasks[i] for i in done if (tasks[i]["actual_min"] or 0) > 0 and (tasks[i]["estimate_min"] or 0) > 0]
    if samples:
        estimate, actual = sum(t["estimate_min"] for t in samples), sum(t["actual_min"] for t in samples)
        facts.update(estimate_min_total=estimate, actual_min_total=actual, est_ratio=round(actual / estimate, 2))
    facts["slipped"] = [
        {
            "task_id": i,
            "title": tasks[i]["title"],
            "slips": replan.slip_count(db, i),
            **({"unwanted": True} if replan.is_unwanted(db, i) else {}),
        }
        for i in sorted(slipped)
        if i in tasks
    ]
    facts["goals_untouched"] = untouched
    return facts


def weekly_facts(db: sqlite3.Connection, week_start: date, tz: str, now: datetime) -> dict[str, Any]:
    """Facts for the ISO week containing `week_start` (Monday to Sunday, local dates in `tz`)."""
    monday = week_start - timedelta(days=week_start.weekday())
    return _facts(db, monday, monday + timedelta(days=6), tz)


def daily_facts(db: sqlite3.Connection, day: date, tz: str, now: datetime) -> dict[str, Any]:
    return _facts(db, day, day, tz)


def _scrub(facts: dict[str, Any]) -> dict[str, Any]:
    """Facts without any user-written titles (stored when a title tripped the crisis gate)."""
    clean = dict(facts)
    for key in ("slipped", "goals_untouched"):
        clean[key] = [{**item, "title": ""} for item in clean.get(key, [])]
    return clean


def _existing(db: sqlite3.Connection, kind: str, start: date) -> sqlite3.Row | None:
    rows = repo.list_reviews(db, type=kind, period_start=start.isoformat())
    return rows[0] if rows else None


def _save(
    db: sqlite3.Connection,
    kind: str,
    start: date,
    end: date,
    facts: dict[str, Any],
    summary: str | None,
    now_s: int,
    review_id: int | None,
) -> int:
    with write_tx(db):
        if review_id is not None:
            repo.update_row(db, "reviews", review_id, {"facts_json": json.dumps(facts), "summary": summary})
            return review_id
        return repo.insert_review(
            db,
            now_s,
            type=kind,
            period_start=start.isoformat(),
            period_end=end.isoformat(),
            facts_json=json.dumps(facts),
            summary=summary,
        )


def _reuse(db: sqlite3.Connection, row: sqlite3.Row) -> ReviewResult:
    link = repo.get_setting(db, f"review_batch:{row['id']}", {})
    return ReviewResult(
        row["id"],
        row["type"],
        json.loads(row["facts_json"]),
        row["summary"],
        batch_id=link.get("batch_id"),
        proposal_ids=list(link.get("proposal_ids", [])),
    )


def daily_review(db: sqlite3.Connection, *, day: date, now: datetime, tz: str) -> ReviewResult:
    """Facts and a template summary for one day (no model call). One review per day."""
    row = _existing(db, "daily", day)
    if row is not None:
        return _reuse(db, row)
    facts = daily_facts(db, day, tz, now)
    summary = summary_from_facts(facts)
    rid = _save(db, "daily", day, day, facts, summary, int(now.timestamp()), None)
    return ReviewResult(rid, "daily", facts, summary)


def _week_dates(scope: str, today: date) -> tuple[date, date]:
    monday = today - timedelta(days=today.weekday())
    if scope == "next_week":
        monday += timedelta(days=7)
    return monday, monday + timedelta(days=6)


def weekly_review(
    db: sqlite3.Connection,
    *,
    week_start: date,
    now: datetime,
    tz: str,
    llm: LLM,
    refresh: bool = False,
    reasoning: str = "none",
    region: str = "US",
) -> ReviewResult:
    """Facts by code, phrasing by the model (validated), suggestions as proposals. Reuses a stored review."""
    monday = week_start - timedelta(days=week_start.weekday())
    sunday = monday + timedelta(days=6)
    row = _existing(db, "weekly", monday)
    if row is not None and not refresh:
        return _reuse(db, row)
    facts = weekly_facts(db, monday, tz, now)
    now_s = int(now.timestamp())
    today = utc_to_local(now, tz).date()
    res = llm_tasks.weekly_review(facts, llm=llm, today=today, reasoning=reasoning, region=region)
    if res.status == "crisis":
        rid = _save(db, "weekly", monday, sunday, _scrub(facts), None, now_s, None if row is None else row["id"])
        return ReviewResult(rid, "weekly", _scrub(facts), None, status="crisis", message=res.message)
    fallback = res.status != "ok"
    summary = res.summary or summary_from_facts(facts)
    rid = _save(db, "weekly", monday, sunday, facts, summary, now_s, None if row is None else row["id"])
    out = ReviewResult(
        rid,
        "weekly",
        facts,
        summary,
        summary_replaced=res.summary_replaced or fallback,
        used_fallback=fallback,
        flag_notice=res.flag_notice,
    )
    if fallback:
        return out
    batch = proposals.new_batch_id()
    for d in res.drafts:
        p = d.payload
        if p.get("goal_id") is not None:
            out.skipped_goal_suggestions += (
                1  # no goal-level writer exists in the plan; goals show up in the facts only
            )
            continue
        if d.kind == "capacity_change":
            start, end = _week_dates(str(p["scope"]), today)
            year, week, _ = start.isocalendar()
            payload = {
                "cap_factor": float(p["factor"]),
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "reason": "Suggested in the weekly review",
                "iso_week": f"{year}-W{week:02d}",
                "why": p.get("why"),
                "scope": p["scope"],
                "questions": [],
            }
            with write_tx(db):
                out.proposal_ids.append(
                    proposals.create_proposal(
                        db, now_s, batch_id=batch, origin="review", kind="capacity_change", payload=payload
                    )
                )
            continue
        task = repo.get_task(db, int(p["task_id"]))
        if task is None or task["status"] != "active":
            continue
        try:
            made = tasks_ops.propose_option(
                db,
                task["id"],
                d.kind,
                now=now,
                tz=tz,
                mvv=p.get("mvv"),
                when=p.get("when"),
                next_actions=p.get("next_actions"),
                why=p.get("why"),
                origin="review",
                batch_id=batch,
            )
        except ValueError:
            continue
        out.proposal_ids.append(made.proposal_id)
    out.batch_id = batch if out.proposal_ids else None
    with write_tx(db):
        repo.set_setting(db, f"review_batch:{rid}", {"batch_id": out.batch_id, "proposal_ids": out.proposal_ids}, now_s)
    return out


def complete_review(
    db: sqlite3.Connection, review_id: int, *, now: datetime, reflection: str | None = None, skipped: bool = False
) -> None:
    """Close an open review as done (optionally with the user's reflection) or skipped."""
    if reflection is not None and len(reflection) > MAX_REFLECTION:
        raise ValueError(f"A reflection is limited to {MAX_REFLECTION} characters.")
    status = "skipped" if skipped else "done"
    values: dict[str, Any] = {"status": status, "done_utc": int(now.timestamp())}
    if reflection is not None and not skipped:
        values["reflection"] = reflection
    with write_tx(db):
        cur = db.execute(
            "UPDATE reviews SET status=?, done_utc=?, reflection=COALESCE(?, reflection) WHERE id=? AND status='open'",
            (status, values["done_utc"], values.get("reflection"), review_id),
        )
        if cur.rowcount != 1:
            raise LookupError(f"review {review_id} is not open")
