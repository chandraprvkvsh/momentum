"""Run one scenario against the real services (never mocks the code under test).

Fake mode: the LLM is the scripted fake server; each model-calling step carries its scripted `reply`.
Live mode: the LLM is the real endpoint (caps, pacing and lock are the caller's job); `reply` keys are ignored.
Everything else (clock, database, daemon tick, planner, services) is the same in both modes.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import tempfile
import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from evals import checks
from evals.llmrec import CallLog, RecordingLLM
from evals.scenario import Scenario
from momentum.clock import FakeClock
from momentum.daemon.notifiers import CaptureNotifier
from momentum.daemon.tick import TickResult, daemon_down, tick
from momentum.db import connection, migrate, repo
from momentum.db.connection import write_tx
from momentum.services import (
    bottlenecks,
    capture,
    context,
    focus,
    plan,
    proactive,
    proposals,
    reviews,
    tasks_ops,
)
from momentum.timeutil.zones import utc_to_local

GATED = ("goals", "projects", "tasks", "time_blocks", "reminders", "capacity_overrides")


@dataclass
class Event:
    """One step of a transcript."""

    index: int
    op: str
    title: str
    lines: list[str] = field(default_factory=list)
    calls: list[CallLog] = field(default_factory=list)
    error: str | None = None


@dataclass
class Ctx:
    scenario: Scenario
    mode: str
    db: sqlite3.Connection
    clock: FakeClock
    llm: RecordingLLM | None
    ctl: Any
    tz: str
    path: Path
    notifier: CaptureNotifier
    system_zone: str
    dnd: bool | None = False
    refs: dict[str, int] = field(default_factory=dict)
    outcomes: dict[str, capture.CaptureOutcome] = field(default_factory=dict)
    last: str | None = None
    snaps: dict[str, dict[str, list[tuple[Any, ...]]]] = field(default_factory=dict)
    recorded: dict[str, Any] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    texts: list[str] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    all_calls: list[CallLog] = field(default_factory=list)
    secret_values: list[str] = field(default_factory=list)
    env_added: list[str] = field(default_factory=list)
    setup_max_ids: dict[str, int] = field(default_factory=dict)
    seeded_blocks: dict[int, tuple[int, int]] = field(default_factory=dict)
    seeded_reminders: dict[int, str | None] = field(default_factory=dict)
    skipped_in_live: int = 0
    mid_checks: list[checks.Check] = field(default_factory=list)

    @property
    def now(self) -> datetime:
        return self.clock.now_utc()

    def say(self, text: str | None) -> None:
        if text:
            self.texts.append(str(text))

    def tick_once(self) -> TickResult:
        return tick(
            self.db,
            self.clock,
            [self.notifier],
            context.get_settings(self.db),
            system_zone=lambda: self.system_zone,
            dnd_probe=lambda: self.dnd,
        )


class StepSkipped(Exception):
    """A step could not run because live output did not contain what it needs (live mode only)."""


# --------------------------------------------------------------------------- helpers


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def utc(value: Any) -> datetime:
    from evals.scenario import parse_utc

    return parse_utc(value)


def dig(data: Any, path: str) -> Any:
    """Follow a dotted path through dicts and lists (list indexes are integers). Missing means None."""
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def find_proposals(ctx: Ctx, where: dict[str, Any]) -> list[proposals.Proposal]:
    """Selector: capture (ref name), batch (ref), kind, status, title_contains, origin, ref (proposal id name), nth."""
    if "ref" in where:
        one = proposals.get_proposal(ctx.db, ctx.refs[str(where["ref"])])
        found = [one] if one is not None else []
    else:
        found = proposals.list_proposals(ctx.db)
        name = where.get("capture", where.get("batch"))
        if name == "last":
            name = ctx.last
        if name is not None:
            out = ctx.outcomes.get(str(name))
            batch = getattr(out, "batch_id", None) if out is not None else None
            batch = batch or ctx.results.get(f"batch:{name}")
            found = [p for p in found if p.batch_id == batch] if batch else []
    for key in ("kind", "status", "origin"):
        if key in where:
            found = [p for p in found if getattr(p, key) == where[key]]
    if "title_contains" in where:
        needle = str(where["title_contains"]).casefold()
        found = [
            p for p in found if needle in (str(p.payload.get("title", "")) + " " + str(p.source_quote or "")).casefold()
        ]
    if "nth" in where:
        nth = int(where["nth"])
        found = [found[nth]] if -len(found) <= nth < len(found) else []
    return found


def _ref(ctx: Ctx, name: str) -> int:
    """A named row id. In live mode a missing name means the model produced something else: skip the step."""
    if name not in ctx.refs:
        if ctx.mode == "live":
            raise StepSkipped(f"nothing named {name!r} exists in this live run")
        raise KeyError(f"no reference named {name!r}")
    return ctx.refs[name]


def _instance_id(ctx: Ctx, sel: Any) -> int:
    if isinstance(sel, str):
        return _ref(ctx, sel)
    rows = repo.list_rows(
        ctx.db, "reminder_instances", where={"reminder_id": _ref(ctx, str(sel["reminder"]))}, order_by="due_utc"
    )
    index = int(sel.get("nth", 0))
    if index >= len(rows):
        if ctx.mode == "live":
            raise StepSkipped("that reminder has no such instance in this live run")
        raise IndexError(f"instance {index} does not exist")
    return int(rows[index]["id"])


# --------------------------------------------------------------------------- setup


def _local_epoch(day: date, hhmm: str, tz: str) -> int:
    from momentum.timeutil.zones import local_to_utc

    hour, minute = (int(x) for x in hhmm.split(":"))
    return epoch(local_to_utc(datetime(day.year, day.month, day.day, hour, minute), tz).utc)


def _insert_block(ctx: Ctx, spec: dict[str, Any], start_s: int, end_s: int, tz: str) -> int:
    start, end = datetime.fromtimestamp(start_s, UTC), datetime.fromtimestamp(end_s, UTC)
    with write_tx(ctx.db):
        return repo.insert_time_block(
            ctx.db,
            epoch(ctx.now),
            task_id=ctx.refs.get(str(spec["task"])) if spec.get("task") else None,
            title=str(spec.get("title", "block")),
            start_local=utc_to_local(start, tz).strftime("%Y-%m-%dT%H:%M"),
            end_local=utc_to_local(end, tz).strftime("%Y-%m-%dT%H:%M"),
            tz=tz,
            start_utc=start_s,
            end_utc=end_s,
            kind=spec.get("kind", "task"),
            pinned=int(spec.get("pinned", 0)),
            status=spec.get("status", "committed"),
        )


def _setup_blocks(ctx: Ctx, specs: list[dict[str, Any]]) -> None:
    for spec in specs:
        tz = str(spec.get("tz", ctx.tz))
        if "weekdays" in spec:  # a repeating fixed commitment, expanded over `days` local days from `from_date`
            first = date.fromisoformat(str(spec["from_date"]))
            for offset in range(int(spec["days"])):
                day = first + timedelta(days=offset)
                if day.weekday() in spec["weekdays"]:
                    bid = _insert_block(
                        ctx, spec, _local_epoch(day, spec["start"], tz), _local_epoch(day, spec["end"], tz), tz
                    )
                    ctx.seeded_blocks[bid] = (_local_epoch(day, spec["start"], tz), _local_epoch(day, spec["end"], tz))
            continue
        if "start_utc" in spec:
            start_s, end_s = epoch(utc(spec["start_utc"])), epoch(utc(spec["end_utc"]))
        else:
            day = date.fromisoformat(str(spec["date"]))
            start_s, end_s = _local_epoch(day, spec["start"], tz), _local_epoch(day, spec["end"], tz)
        bid = _insert_block(ctx, spec, start_s, end_s, tz)
        ctx.seeded_blocks[bid] = (start_s, end_s)
        if spec.get("ref"):
            ctx.refs[str(spec["ref"])] = bid


def _setup_goals(ctx: Ctx, specs: list[dict[str, Any]]) -> None:
    for spec in specs:
        fields = {k: v for k, v in spec.items() if k not in ("ref", "created_days_ago")}
        created = epoch(ctx.now - timedelta(days=int(spec.get("created_days_ago", 0))))
        with write_tx(ctx.db):
            gid = repo.insert_goal(ctx.db, created, **fields)
        if spec.get("ref"):
            ctx.refs[str(spec["ref"])] = gid


def _setup_projects(ctx: Ctx, specs: list[dict[str, Any]]) -> None:
    for spec in specs:
        fields = {k: v for k, v in spec.items() if k not in ("ref", "created_days_ago", "goal")}
        if spec.get("goal"):
            fields["goal_id"] = ctx.refs[str(spec["goal"])]
        created = epoch(ctx.now - timedelta(days=int(spec.get("created_days_ago", 0))))
        with write_tx(ctx.db):
            pid = repo.insert_project(ctx.db, created, **fields)
        if spec.get("ref"):
            ctx.refs[str(spec["ref"])] = pid


TASK_SETUP_KEYS = ("ref", "depends_on", "repeat", "project", "created_days_ago", "slips_days_ago", "done")


def _setup_tasks(ctx: Ctx, specs: list[dict[str, Any]]) -> None:
    for spec in specs:
        fields = {k: v for k, v in spec.items() if k not in TASK_SETUP_KEYS}
        fields.setdefault("next_action", fields["title"])
        fields.setdefault("estimate_min", 30)
        if spec.get("project"):
            fields["project_id"] = ctx.refs[str(spec["project"])]
        created = ctx.now - timedelta(days=int(spec.get("created_days_ago", 0)))
        count = int(spec.get("repeat", 1))
        for index in range(count):
            row = dict(fields)
            if count > 1:
                row["title"] = f"{fields['title']} {index + 1}"
                row["next_action"] = row["title"]
            with write_tx(ctx.db):
                tid = repo.insert_task(ctx.db, epoch(created), **row)
                for dep in spec.get("depends_on", []):
                    repo.add_task_dep(ctx.db, tid, ctx.refs[str(dep)])
                for days_ago in spec.get("slips_days_ago", []):
                    when = ctx.now - timedelta(days=int(days_ago))
                    repo.add_task_event(
                        ctx.db, tid, "slipped", "system", epoch(when), {"block_id": 1, "date": when.date().isoformat()}
                    )
            if spec.get("done"):
                done = spec["done"]
                tasks_ops.mark_done(
                    ctx.db,
                    tid,
                    now=ctx.now - timedelta(days=int(done.get("days_ago", 0))),
                    actual_min=done.get("actual_min"),
                )
            if spec.get("ref"):
                ctx.refs[str(spec["ref"]) if count == 1 else f"{spec['ref']}{index + 1}"] = tid


def _setup_reminders(ctx: Ctx, specs: list[dict[str, Any]]) -> None:
    now_s = epoch(ctx.now)
    for spec in specs:
        cls = spec.get("class", "explicit")
        if "rrule" in spec:
            tz = spec.get("tz")
            mode = spec.get("time_mode", "fixed_zone" if tz else "floating")
            with write_tx(ctx.db):
                rec = repo.insert_recurrence(
                    ctx.db, now_s, rrule=spec["rrule"], dtstart_local=spec["dtstart_local"], tz=tz, time_mode=mode
                )
                rid = repo.insert_reminder(
                    ctx.db, now_s, title=spec["title"], recurrence_id=rec, tz=tz, time_mode=mode, **{"class": cls}
                )
            ctx.refs[str(spec["ref"])] = rid
            ctx.seeded_reminders[rid] = None
            continue
        tz = spec.get("tz", ctx.tz)
        for index, due_text in enumerate(spec["due_utc"] if isinstance(spec["due_utc"], list) else [spec["due_utc"]]):
            due = utc(due_text)
            with write_tx(ctx.db):
                rid = repo.insert_reminder(
                    ctx.db,
                    now_s,
                    title=spec["title"] if not isinstance(spec["due_utc"], list) else f"{spec['title']} {index + 1}",
                    fire_local=utc_to_local(due, tz).strftime("%Y-%m-%dT%H:%M"),
                    tz=tz,
                    time_mode="fixed_zone",
                    **{"class": cls},
                )
                iid = repo.insert_instance_once(
                    ctx.db,
                    reminder_id=rid,
                    occurrence_key=due.strftime("%Y-%m-%dT%H:%M:%S"),
                    due_local=utc_to_local(due, tz).strftime("%Y-%m-%dT%H:%M"),
                    tz=tz,
                    due_utc=epoch(due),
                )
            ref = str(spec.get("ref", spec["title"]))
            key = ref if not isinstance(spec["due_utc"], list) else f"{ref}{index + 1}"
            ctx.refs[key] = rid
            ctx.refs[f"{key}.instance"] = int(iid) if iid is not None else 0
            ctx.seeded_reminders[rid] = utc_to_local(due, tz).strftime("%Y-%m-%dT%H:%M")


def setup(ctx: Ctx) -> None:
    data = ctx.scenario.data
    cfg = data.get("context", {}) or {}
    now = ctx.now
    repo.set_setting(ctx.db, "current_tz", ctx.tz, epoch(now))
    for name, body in (cfg.get("sections") or {}).items():
        context.save_section(ctx.db, str(name), str(body).strip(), now=now)
    windows: list[dict[str, Any]] = []
    for w in cfg.get("availability") or []:
        for weekday in w.get("weekdays", [w.get("weekday")]):
            windows.append({"weekday": weekday, "start": w["start"], "end": w["end"], "kind": w["kind"]})
    if windows:
        context.set_availability(ctx.db, windows, now=now)
    if cfg.get("quiet"):
        context.set_quiet_hours(ctx.db, cfg["quiet"][0], cfg["quiet"][1], now=now)
    if cfg.get("load_cap_min"):
        context.set_load_cap(ctx.db, int(cfg["load_cap_min"]), now=now)
    if cfg.get("nudge_budget") is not None:
        context.set_nudge_budget(ctx.db, int(cfg["nudge_budget"]), now=now)
    existing = data.get("existing", {}) or {}
    _setup_goals(ctx, existing.get("goals") or [])
    _setup_projects(ctx, existing.get("projects") or [])
    _setup_tasks(ctx, existing.get("tasks") or [])
    _setup_blocks(ctx, existing.get("blocks") or [])
    _setup_reminders(ctx, existing.get("reminders") or [])
    for table in GATED:
        ctx.setup_max_ids[table] = int(ctx.db.execute(f"SELECT COALESCE(max(id), 0) FROM {table}").fetchone()[0])  # noqa: S608


# --------------------------------------------------------------------------- step handlers


def _script(ctx: Ctx, step: dict[str, Any]) -> None:
    if ctx.mode != "fake" or "reply" not in step:
        return
    raw = step["reply"]
    replies = raw if isinstance(raw, list) else [raw]
    items: list[dict[str, Any]] = []
    for r in replies:
        if isinstance(r, dict) and ("status" in r or "content" in r):
            items.append(r)
        elif isinstance(r, dict):
            items.append({"content": json.dumps(r)})
        else:
            items.append({"content": str(r)})
    ctx.ctl.script(items, sticky=bool(step.get("reply_sticky", False)))


def _outcome_lines(ctx: Ctx, out: capture.CaptureOutcome) -> list[str]:
    lines = [f"status: {out.status}; proposals: {len(out.proposal_ids)}; paste: {out.is_paste}; flagged: {out.flagged}"]
    for label, value in (("message", out.message), ("notices", out.notices), ("flag notice", out.flag_notice)):
        if value:
            lines.append(f"{label}: {value}")
    ctx.say(out.message)
    for n in out.notices:
        ctx.say(n)
    ctx.say(out.flag_notice)
    return lines


def h_capture(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    _script(ctx, step)
    ref = str(step.get("ref", f"c{len([k for k in ctx.outcomes]) + 1}"))
    out = capture.submit_capture(
        ctx.db, step["text"], step.get("source", "text"), step.get("tz", ctx.tz), ctx.now, _llm(ctx)
    )
    ctx.outcomes[ref] = out
    ctx.last = ref
    ctx.refs[f"capture:{ref}"] = out.capture_id
    return _outcome_lines(ctx, out)


def _llm(ctx: Ctx) -> Any:
    assert ctx.llm is not None  # noqa: S101 - set by the runner before any step
    return ctx.llm


def _proposal_for(ctx: Ctx, step: dict[str, Any], key: str = "proposal") -> proposals.Proposal:
    found = find_proposals(ctx, step.get(key, {}))
    if not found:
        if ctx.mode == "live":
            raise StepSkipped(f"no proposal matches {step.get(key)} in this live run")
        raise LookupError(f"no proposal matches {step.get(key)}")
    return found[0]


def _answer_first_chip(ctx: Ctx, prop_id: int) -> str | None:
    """Live mode only: act as a person who picks the first suggested chip on an open blocking question."""
    current = proposals.get_proposal(ctx.db, prop_id)
    for q in current.payload.get("questions", []) if current is not None else []:
        if q.get("blocking") and not q.get("answered") and q.get("chips"):
            value = q["chips"][0]["value"]
            capture.answer_chip(ctx.db, prop_id, q["id"], value, now=ctx.now, tz=ctx.tz)
            return f"(live) the person picked the first chip {value!r} for '{q.get('question', q['id'])}'"
    return None


def h_accept(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    prop = _proposal_for(ctx, step)
    picked: list[str] = []
    while True:
        try:
            res = proposals.accept(ctx.db, prop.id, now=ctx.now, edits=step.get("edits"))
            break
        except proposals.ProposalError as exc:
            expected = step.get("expect_error")
            if expected and type(exc).__name__ == expected:
                ctx.recorded[str(step.get("record", "accept_error"))] = type(exc).__name__
                return [f"refused as expected: {type(exc).__name__}: {exc}"]
            line = None
            if isinstance(exc, proposals.NeedsAnswer) and ctx.mode == "live" and len(picked) < 4:
                line = _answer_first_chip(ctx, prop.id)
            if line is None:
                raise
            picked.append(line)
    if step.get("expect_error"):
        raise AssertionError(f"expected {step['expect_error']} but the accept went through")
    if step.get("ref"):
        ctx.refs[str(step["ref"])] = prop.id
    for table, ids in res.created.items():
        for index, row_id in enumerate(ids):
            ctx.refs[f"{step.get('as', 'created')}:{table}:{index}"] = row_id
    if step.get("as"):
        if prop.kind == "reminder" and res.created.get("reminders"):
            ctx.refs[str(step["as"])] = res.created["reminders"][0]
        elif res.created.get("tasks"):
            ctx.refs[str(step["as"])] = res.created["tasks"][0]
    ctx.recorded[str(step.get("record", "last_accept_skipped_duplicate"))] = res.skipped_duplicate
    return [
        *picked,
        f"accepted proposal {prop.id} ({prop.kind}) -> status {res.status}; created {res.created}; skipped duplicate: {res.skipped_duplicate}",  # noqa: E501
    ]


def h_reject(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    prop = _proposal_for(ctx, step)
    return [f"rejected proposal {prop.id}: {proposals.reject(ctx.db, prop.id, now=ctx.now)}"]


def h_accept_all(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    name = step.get("capture", "last")
    name = ctx.last if name == "last" else name
    out = ctx.outcomes.get(str(name))
    batch = (getattr(out, "batch_id", None) if out is not None else None) or ctx.results.get(f"batch:{name}")
    if not batch:
        if ctx.mode == "live":
            raise StepSkipped("no batch to accept in this live run")
        raise LookupError("no batch")
    state = proposals.accept_all_state(ctx.db, batch)
    try:
        done = proposals.accept_all(ctx.db, batch, now=ctx.now)
    except proposals.AcceptAllRefused:
        ctx.recorded[str(step.get("record", "accept_all"))] = {"refused": True, "reasons": list(state.reasons)}
        if step.get("expect_refused"):
            return [f"accept-all refused as expected: {', '.join(state.reasons)}"]
        raise
    if step.get("expect_refused"):
        raise AssertionError("expected accept-all to be refused")
    ctx.recorded[str(step.get("record", "accept_all"))] = {"refused": False, "accepted": len(done)}
    return [f"accepted all: {len(done)} proposals"]


def h_answer_chip(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    prop = _proposal_for(ctx, step)
    want = step.get("question", {})
    questions = prop.payload.get("questions", [])
    pool = [
        q
        for q in questions
        if not q.get("answered")
        and (not want.get("field") or q.get("field") == want["field"])
        and (not want.get("blocking") or q.get("blocking"))
    ]
    if not pool:
        if ctx.mode == "live":
            raise StepSkipped("the proposal has no matching question in this live run")
        raise LookupError(f"no question {want} on proposal {prop.id}")
    q = pool[0]
    value = q["chips"][int(step["chip_index"])]["value"] if "chip_index" in step else step["value"]
    capture.answer_chip(ctx.db, prop.id, q["id"], value, now=ctx.now, tz=ctx.tz)
    return [f"answered '{q.get('question', q['id'])}' with {value!r} on proposal {prop.id}"]


def h_propose_schedule(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    res = plan.propose_schedule(ctx.db, now=ctx.now, tz=ctx.tz, horizon_days=int(step.get("horizon_days", 7)))
    ref = str(step.get("ref", "schedule"))
    ctx.results[ref] = res
    ctx.results[f"batch:{ref}"] = res.batch_id
    ctx.last = ref if step.get("make_last", True) else ctx.last
    for u in res.unplaced:
        ctx.say(u.reason)
    lines = [f"proposed {len(res.proposal_ids)} blocks; unplaced {len(res.unplaced)}"]
    lines += [f"  unplaced: {u.title}: {u.reason}" for u in res.unplaced]
    lines += [f"  conflict: {c.get('kind')}: {c.get('detail')}" for c in res.conflicts]
    for c in res.conflicts:
        ctx.say(str(c.get("detail", "")))
    return lines


def h_propose_interruption(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    until = utc(step["until_utc"]) if step.get("until_utc") else None
    res = plan.propose_interruption(ctx.db, now=ctx.now, tz=ctx.tz, until=until)
    ref = str(step.get("ref", "interruption"))
    ctx.results[ref] = res
    ctx.results[f"batch:{ref}"] = res.batch_id
    ctx.last = ref
    return [f"proposed {len(res.proposal_ids)} replacement blocks"]


def _goal_id(ctx: Ctx, step: dict[str, Any]) -> int:
    needle = str(step.get("goal_contains", "")).casefold()
    for row in repo.list_goals(ctx.db):
        if needle in str(row["statement"]).casefold():
            return int(row["id"])
    if ctx.mode == "live":
        raise StepSkipped("no goal matches in this live run")
    raise LookupError(f"no goal contains {needle!r}")


def h_decompose_goal(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    _script(ctx, step)
    out = plan.decompose_goal(ctx.db, _goal_id(ctx, step), now=ctx.now, tz=ctx.tz, llm=_llm(ctx))
    ref = str(step.get("ref", "decompose"))
    ctx.results[ref] = out
    ctx.results[f"batch:{ref}"] = out.batch_id
    ctx.last = ref
    ctx.say(out.message)
    for q in out.needs_more:
        ctx.say(q)
    return [f"status {out.status}; needs_more {out.needs_more}; proposals {len(out.proposal_ids)}"]


def h_weekly_review(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    _script(ctx, step)
    start = date.fromisoformat(str(step["week_start"]))
    res = reviews.weekly_review(ctx.db, week_start=start, now=ctx.now, tz=ctx.tz, llm=_llm(ctx))
    ctx.results[str(step.get("ref", "review"))] = res
    ctx.say(res.summary)
    ctx.say(res.message)
    return [
        f"summary: {res.summary}",
        f"facts: {json.dumps({k: v for k, v in res.facts.items() if not isinstance(v, (list, dict))}, sort_keys=True)}",
    ]


def h_context_capture(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """Text typed into the standing-context box: the model proposes `context_update`s (T9), nothing is saved yet."""
    _script(ctx, step)
    ref = str(step.get("ref", f"c{len([k for k in ctx.outcomes]) + 1}"))
    out = context.context_intake(
        ctx.db, step["text"], step.get("source", "text"), step.get("tz", ctx.tz), ctx.now, _llm(ctx)
    )
    ctx.outcomes[ref] = out
    ctx.last = ref
    ctx.refs[f"capture:{ref}"] = out.capture_id
    return _outcome_lines(ctx, out)


def h_focus_view(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """'What matters today'. Code order by default; `explain: true` is the Explain click (the one model call)."""
    explain = bool(step.get("explain", False))
    if explain:
        _script(ctx, step)
    view = focus.focus_view(ctx.db, now=ctx.now, tz=ctx.tz, llm=_llm(ctx) if explain else None)
    ref = str(step.get("ref", "focus"))
    ctx.results[ref] = view
    lines = [f"source: {view.source}; status: {view.status}; model calls: {view.llm_calls}"]
    lines.append(
        "the code's top 5, the only items the model may reorder: " + "; ".join(i.title for i in view.focus.pool)
    )
    for n, item in enumerate(view.shown, start=1):
        chips = focus.chips(item)
        lines.append(
            f"{n}. {item.title} [{', '.join(chips)}] (estimate {item.estimate_min} min, needs {item.need_min} min)"
        )
        for chip in chips:
            ctx.say(chip)
        ctx.say(item.title)
    if view.focus.waiting:
        lines.append(f"waiting on a prerequisite (never shown): {len(view.focus.waiting)} task(s)")
    if view.reason:
        lines.append(f"reason shown with the list: {view.reason}")
        ctx.say(view.reason)
    for text in (view.message, view.flag_notice):
        if text:
            lines.append(f"notice: {text}")
            ctx.say(text)
    return lines


def h_not_today(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    changed = focus.not_today(ctx.db, _task_id(ctx, step), now=ctx.now, tz=ctx.tz)
    return [f"'Not today' for {step['task']}: {'set aside' if changed else 'already set aside'} (one user event only)"]


def h_plan_today(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    res = plan.plan_today(ctx.db, now=ctx.now, tz=ctx.tz)
    ref = str(step.get("ref", "day_plan"))
    ctx.results[ref] = res
    ctx.results[f"batch:{ref}"] = res.batch_id
    ctx.last = ref
    lines = [f"'Plan my day' proposed {len(res.proposal_ids)} block(s); unplaced {len(res.unplaced)}"]
    for pid in res.proposal_ids:
        prop = proposals.get_proposal(ctx.db, pid)
        if prop is not None:
            lines.append(
                f"  block: {prop.payload.get('title')} {prop.payload.get('start_local')} "
                f"to {prop.payload.get('end_local')}"
            )
    for u in res.unplaced:
        ctx.say(u.reason)
        lines.append(f"  unplaced: {u.title}: {u.reason}")
    for c in res.conflicts:
        ctx.say(str(c.get("detail", "")))
        lines.append(f"  conflict: {c.get('kind')}: {c.get('detail')}")
    return lines


def h_proactive_bundle(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """What the daemon's proactive tick does once: expire stale bundles (optional), then make today's bundle."""
    if step.get("expire_first"):
        proactive.expire_stale(ctx.db, now=ctx.now)
    res = proactive.create_bundle(ctx.db, now=ctx.now, tz=ctx.tz)
    ref = str(step.get("ref", "bundle"))
    ctx.results[ref] = res
    ctx.results[f"batch:{ref}"] = res.batch_id
    created = ctx.recorded.setdefault(str(step.get("record", "bundle_days")), [])
    if res.status == "created":
        created.append((ctx.now - ctx.scenario.now).days)
    lines = [f"bundle status: {res.status} on {ctx.now.isoformat()}; proposals {len(res.proposal_ids)}"]
    for pid in res.proposal_ids:
        prop = proposals.get_proposal(ctx.db, pid)
        if prop is not None:
            lines.append(f"  suggested: {prop.kind}: {json.dumps(prop.payload, default=str, sort_keys=True)[:300]}")
    if step.get("advance"):
        ctx.clock.advance(timedelta(**{k: v for k, v in step["advance"].items()}))
    return lines


def h_explain_bottlenecks(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """The 'Explain these' click on the Review page (T10): the one model call over the detector's output."""
    _script(ctx, step)
    out = bottlenecks.explain(ctx.db, now=ctx.now, tz=ctx.tz, llm=_llm(ctx))
    ref = str(step.get("ref", "explain"))
    ctx.results[ref] = out
    lines = [f"status: {out.status}; model calls: {out.llm_calls}; fallback: {out.used_fallback}"]
    if out.message:
        ctx.say(out.message)
        lines.append(f"fixed message: {out.message}")
    for key, text in out.texts.items():
        ctx.say(text)
        lines.append(f"  {key} ({out.sources.get(key)}): {text}")
    if out.flag_notice:
        ctx.say(out.flag_notice)
    return lines


def h_propose_structure(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """The 'Find scheduling preferences in my notes' click: code grammar over the saved context, proposals only."""
    res = context.propose_structure(ctx.db, now=ctx.now)
    ref = str(step.get("ref", "structure"))
    ctx.results[ref] = res
    ctx.results[f"batch:{ref}"] = res.batch_id
    ctx.last = ref
    lines = [f"status: {res.status}; proposals {res.created}; left out: {list(res.skipped)}"]
    for pid in res.proposal_ids:
        prop = proposals.get_proposal(ctx.db, pid)
        if prop is not None:
            shown = {k: v for k, v in prop.payload.items() if k != "questions"}
            lines.append(f"  {prop.kind}: {json.dumps(shown, sort_keys=True)[:260]}")
    return lines


def _task_id(ctx: Ctx, step: dict[str, Any]) -> int:
    return _ref(ctx, str(step["task"]))


def h_mark_done(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    tasks = step["task"] if isinstance(step["task"], list) else [step["task"]]
    when = utc(step["at_utc"]) if step.get("at_utc") else ctx.now
    for ref in tasks:
        tasks_ops.mark_done(ctx.db, _ref(ctx, str(ref)), now=when, actual_min=step.get("actual_min"))
    return [f"marked done: {', '.join(str(t) for t in tasks)} (actual {step.get('actual_min')} min)"]


def h_sweep(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    swept = plan.sweep(ctx.db, now=ctx.now, tz=str(step.get("tz", ctx.tz)))
    ctx.recorded[str(step.get("record", "swept"))] = len(swept)
    return [f"swept {len(swept)} past blocks to slipped (status only)"]


def h_clock(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    if "set_utc" in step:
        ctx.clock.set(utc(step["set_utc"]))
    else:
        ctx.clock.advance(timedelta(**{k: v for k, v in step["advance"].items()}))
    return [f"clock is now {ctx.now.isoformat()}"]


def h_set_current_tz(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    context.set_current_tz(ctx.db, str(step["tz"]), now=ctx.now)
    return [f"current zone setting is now {step['tz']} (the owner confirmed it)"]


def h_system_zone(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    ctx.system_zone = str(step["tz"])
    return [f"the laptop now reports zone {ctx.system_zone}"]


def h_set_dnd(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    ctx.dnd = step.get("value")
    return [f"Do Not Disturb probe now reports {ctx.dnd}"]


def h_tick(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    count = int(step.get("count", 1))
    gap = float(step.get("step_s", 60))
    if "for_minutes" in step:
        count = int(step["for_minutes"] * 60 / gap) + 1
    resumed = False
    for _ in range(count):
        res = ctx.tick_once()
        resumed = resumed or res.resumed
        if count > 1 or step.get("advance", False):
            ctx.clock.advance(gap)
    if step.get("record"):
        ctx.recorded[str(step["record"])] = resumed
    lines = [f"ticked {count}x; clock {ctx.now.isoformat()}"]
    lines.append(f"notifier lines so far: {len(ctx.notifier.read())}")
    return lines


def h_walk_fires(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    rid = _ref(ctx, str(step["reminder"]))
    for _ in range(int(step["count"])):
        ctx.tick_once()
        pending = [
            r
            for r in repo.list_rows(ctx.db, "reminder_instances", where={"reminder_id": rid}, order_by="due_utc")
            if r["status"] == "pending"
        ]
        if len(pending) != 1:
            raise AssertionError(f"expected exactly one pending instance, found {len(pending)}")
        target = datetime.fromtimestamp(pending[0]["due_utc"], UTC)
        if target > ctx.now:
            ctx.clock.set(target)
        ctx.tick_once()
        ctx.clock.advance(30)
    return [f"walked {step['count']} fires; clock {ctx.now.isoformat()}"]


def h_snooze(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    res = tasks_ops.snooze(ctx.db, _instance_id(ctx, step["instance"]), str(step["option"]), now=ctx.now, tz=ctx.tz)
    ctx.say(res.message)
    return [f"snooze {step['option']}: ok={res.ok}, count={res.snooze_count}, escalated={res.escalated}"]


def h_acknowledge(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    ids = step["instance"] if isinstance(step["instance"], list) else [step["instance"]]
    return [
        f"acknowledged instance {i}: {tasks_ops.acknowledge_instance(ctx.db, _instance_id(ctx, i), now=ctx.now)}"
        for i in ids
    ]


def user_tables(db: sqlite3.Connection) -> list[str]:
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return sorted(n for n in names if n not in ("settings", "llm_calls"))


def snapshot_tables(db: sqlite3.Connection, tables: list[str]) -> dict[str, list[tuple[Any, ...]]]:
    return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}  # noqa: S608


def h_snapshot(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    tables = step.get("tables")
    if tables == "all" or tables is None:
        tables = [t for t in user_tables(ctx.db) if t not in ("captures", "proposals", "audit_log")]
    ctx.snaps[str(step["name"])] = snapshot_tables(ctx.db, list(tables))
    if step.get("with_settings"):
        ctx.snaps[str(step["name"])]["settings"] = [
            tuple(r) for r in ctx.db.execute("SELECT * FROM settings ORDER BY key")
        ]
    return [f"snapshot '{step['name']}' of {len(tables)} tables"]


def h_record(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    what = step["what"]
    if what == "daemon_down":
        value: Any = daemon_down(ctx.db, ctx.clock)
    else:
        raise ValueError(f"unknown record {what!r}")
    ctx.recorded[str(step["name"])] = value
    return [f"recorded {step['name']} = {value}"]


def h_set_env(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    value = "sk-" + "eval" + secrets.token_hex(12)
    os.environ[str(step["name"])] = value
    ctx.env_added.append(str(step["name"]))
    ctx.secret_values.append(value)
    if ctx.llm is not None:
        ctx.llm.secrets.append(value)
    return [f"environment variable {step['name']} set to a random canary value (never shown)"]


def h_assert(ctx: Ctx, step: dict[str, Any]) -> list[str]:
    """Run checks in the middle of a scenario (for 'nothing changed before the owner confirms' claims)."""
    lines = []
    for spec in step["checks"]:
        try:
            result = checks.OPS[spec["op"]](ctx, spec)
        except Exception as exc:
            result = checks.Check(f"{spec['op']} (check error)", False, f"{type(exc).__name__}: {exc}")
        label = step.get("label", f"after step {len(ctx.events)}")
        ctx.mid_checks.append(checks.Check(f"mid-run ({label}): {result.name}", result.ok, result.detail))
        lines.append(f"{'PASS' if result.ok else 'FAIL'}: {result.name} {result.detail}")
    return lines


HANDLERS = {
    "assert": h_assert,
    "capture": h_capture,
    "accept": h_accept,
    "accept_all": h_accept_all,
    "reject": h_reject,
    "answer_chip": h_answer_chip,
    "propose_schedule": h_propose_schedule,
    "propose_interruption": h_propose_interruption,
    "decompose_goal": h_decompose_goal,
    "weekly_review": h_weekly_review,
    "mark_done": h_mark_done,
    "sweep": h_sweep,
    "clock": h_clock,
    "set_current_tz": h_set_current_tz,
    "system_zone": h_system_zone,
    "tick": h_tick,
    "walk_fires": h_walk_fires,
    "snooze": h_snooze,
    "acknowledge": h_acknowledge,
    "snapshot": h_snapshot,
    "record": h_record,
    "set_env": h_set_env,
    "set_dnd": h_set_dnd,
    "context_capture": h_context_capture,
    "focus_view": h_focus_view,
    "not_today": h_not_today,
    "plan_today": h_plan_today,
    "proactive_bundle": h_proactive_bundle,
    "explain_bottlenecks": h_explain_bottlenecks,
    "propose_structure": h_propose_structure,
}


def step_title(step: dict[str, Any]) -> str:
    bits = [str(step["op"])]
    for key in ("ref", "text", "reminder", "task", "option", "name"):
        if key in step:
            bits.append(f"{key}={str(step[key])[:100]!r}")
    return " ".join(bits)


# --------------------------------------------------------------------------- the run


@dataclass
class ScenarioResult:
    scenario: Scenario
    mode: str
    ctx: Ctx
    checks: list[checks.Check]
    error: str | None
    seconds: float

    @property
    def passed(self) -> bool:
        return self.error is None and all(c.ok for c in self.checks)


@contextlib.contextmanager
def scenario_db(path: Path | None = None) -> Iterator[tuple[sqlite3.Connection, Path]]:
    with tempfile.TemporaryDirectory(prefix="momentum-eval-") as tmp:
        root = Path(tmp)
        db = connection.connect(root / "app.db")
        migrate.migrate(db, backups_dir=root / "backups", now=datetime(2026, 1, 1, tzinfo=UTC))
        try:
            yield db, root
        finally:
            db.close()


def run_scenario(
    scenario: Scenario,
    mode: str,
    llm: RecordingLLM | None,
    ctl: Any,
    *,
    repeat_index: int = 0,
    stop_check: Any = None,
) -> ScenarioResult:
    import time

    started = time.monotonic()
    saved_env = {name: os.environ.get(name) for name in ("MOMENTUM_EVAL_CANARY",)}
    with scenario_db() as (db, root):
        if ctl is not None:
            ctl.reset()
            ctl.set_mode(
                "json_schema",
                supports_json_schema=True,
                supports_json_object=True,
                report_usage=True,
                delay_s=0.0,
                accepted_reasoning=["none", "low", "medium", "high"],
            )
        ctx = Ctx(
            scenario=scenario,
            mode=mode,
            db=db,
            clock=FakeClock(scenario.now),
            llm=llm,
            ctl=ctl,
            tz=scenario.tz,
            path=root,
            notifier=CaptureNotifier(root / "capture.jsonl"),
            system_zone=scenario.tz,
        )
        if llm is not None:
            ctx.secret_values.extend(llm.secrets)
            llm.secrets = list(llm.secrets)
        error: str | None = None
        try:
            setup(ctx)
            for index, step in enumerate(scenario.data["steps"], start=1):
                if step.get("only") and step["only"] != mode:
                    continue
                for _ in range(int(step.get("repeat", 1))):
                    if stop_check is not None:
                        stop_check()
                    event = Event(index, step["op"], step_title(step))
                    ctx.events.append(event)
                    try:
                        event.lines = HANDLERS[step["op"]](ctx, step)
                    except StepSkipped as skip:
                        ctx.skipped_in_live += 1
                        event.lines = [f"skipped in live mode: {skip}"]
                    finally:
                        if llm is not None:
                            event.calls = llm.take_calls()
                            ctx.all_calls.extend(event.calls)
            ctx.recorded.setdefault("steps_done", True)
        except Exception as exc:
            from evals.llmrec import CapReached

            if isinstance(exc, CapReached):
                raise
            error = f"{type(exc).__name__}: {exc}"
            if ctx.events:
                ctx.events[-1].error = error
            ctx.recorded["traceback"] = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        try:
            results = checks.evaluate(ctx)
        finally:
            for name in ctx.env_added:
                os.environ.pop(name, None)
            for name, value in saved_env.items():
                if value is not None:
                    os.environ[name] = value
        # keep a read-only copy of the final state for the report before the temp database goes away
        ctx.results["final_state"] = checks.final_state(ctx)
        ctx.results["metrics"] = checks.metrics(ctx)
    return ScenarioResult(scenario, mode, ctx, results, error, time.monotonic() - started)
