"""Assertions over a finished scenario run: `expect` (fake) or `live.invariants` (live), plus global invariants.

Every check returns `Check(name, ok, detail)`. Details show actual values but never credentials.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from momentum.daemon import copy as daemon_copy
from momentum.db import repo
from momentum.llm import copy_rules
from momentum.planner import capacity
from momentum.services import context, plan, proposals
from momentum.services import focus as focus_service
from momentum.timeutil.recurrence import occurrences
from momentum.timeutil.zones import utc_to_local

if TYPE_CHECKING:
    from evals.engine import Ctx

GATED = ("goals", "projects", "tasks", "time_blocks", "reminders", "capacity_overrides")
MAX_ITEMS_PER_CAPTURE = 9  # 8 items plus one capacity_change (ADDENDUM-2 #6)
SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD)", re.I)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


def _ok(name: str, detail: str = "") -> Check:
    return Check(name, True, detail)


def _bad(name: str, detail: str) -> Check:
    return Check(name, False, detail)


# --------------------------------------------------------------------------- value specs


def match(actual: Any, spec: dict[str, Any]) -> tuple[bool, str]:
    """Compare `actual` with the spec keys present: equals, not_equals, one_of, is_null, present, contains, gte, lte."""
    problems: list[str] = []
    if "equals" in spec and actual != spec["equals"]:
        problems.append(f"equals {spec['equals']!r}")
    if "not_equals" in spec and actual == spec["not_equals"]:
        problems.append(f"not equal to {spec['not_equals']!r}")
    if "one_of" in spec and actual not in spec["one_of"]:
        problems.append(f"one of {spec['one_of']!r}")
    if spec.get("is_null") is True and actual is not None:
        problems.append("null")
    if spec.get("is_null") is False and actual is None:
        problems.append("not null")
    if spec.get("present") is True and actual in (None, "", [], {}):
        problems.append("present")
    if "contains" in spec and spec["contains"] not in (actual if isinstance(actual, (list, str)) else str(actual)):
        problems.append(f"contains {spec['contains']!r}")
    if "gte" in spec and not (isinstance(actual, (int, float)) and actual >= spec["gte"]):
        problems.append(f">= {spec['gte']}")
    if "lte" in spec and not (isinstance(actual, (int, float)) and actual <= spec["lte"]):
        problems.append(f"<= {spec['lte']}")
    return (not problems, "" if not problems else f"got {actual!r}, wanted " + " and ".join(problems))


def _count_ok(count: int, spec: dict[str, Any]) -> tuple[bool, str]:
    wants = {k: spec[k] for k in ("equals", "min", "max") if k in spec}
    ok = (
        ("equals" not in wants or count == wants["equals"])
        and ("min" not in wants or count >= wants["min"])
        and ("max" not in wants or count <= wants["max"])
    )
    return ok, f"count {count}, wanted {wants}"


def _dig(data: Any, path: str) -> Any:
    from evals.engine import dig

    return dig(data, path)


def _pval(p: proposals.Proposal, path: str) -> Any:
    """A payload path, or '@attribute' for a field of the proposal itself (for example @dedupe_of_task_id)."""
    if not path.startswith("@"):
        return _dig(p.payload, path)
    head, _, rest = path[1:].partition(".")
    value = getattr(p, head)
    return _dig(value, rest) if rest else value


def _props(ctx: Ctx, where: dict[str, Any] | None) -> list[proposals.Proposal]:
    from evals.engine import find_proposals

    return (
        find_proposals(ctx, {"capture": "last", **(where or {})})
        if (where or {}).get("ref") is None and not (where or {}).get("all_batches")
        else find_proposals(ctx, where or {})
    )


def _all_props(ctx: Ctx, where: dict[str, Any] | None = None) -> list[proposals.Proposal]:
    from evals.engine import find_proposals

    w = dict(where or {})
    if w.pop("all_batches", False) or "ref" in w:
        return find_proposals(ctx, w)
    if "capture" not in w and "batch" not in w:
        return find_proposals(ctx, w)
    return find_proposals(ctx, w)


# --------------------------------------------------------------------------- the check ops


def op_proposal_kinds(ctx: Ctx, spec: dict[str, Any]) -> Check:
    kinds = [p.kind for p in _all_props(ctx, spec.get("where"))]
    want = list(spec["equals"])
    if spec.get("sorted"):
        kinds, want = sorted(kinds), sorted(want)
    return _ok("proposal_kinds", str(kinds)) if kinds == want else _bad("proposal_kinds", f"got {kinds}, wanted {want}")


def op_proposal_count(ctx: Ctx, spec: dict[str, Any]) -> Check:
    n = len(_all_props(ctx, spec.get("where")))
    ok, detail = _count_ok(n, spec)
    return Check(f"proposal_count {spec.get('where', '')}", ok, detail)


def op_proposal_field(ctx: Ctx, spec: dict[str, Any]) -> Check:
    found = _all_props(ctx, spec.get("where"))
    name = f"proposal_field {spec['path']}"
    if not found:
        return _bad(name, f"no proposal matches {spec.get('where')}")
    targets = found if spec.get("all") else found[:1]
    for p in targets:
        ok, detail = match(_pval(p, spec["path"]), spec)
        if not ok:
            return _bad(name, f"proposal {p.id} ({p.kind}): {detail}")
    return _ok(name, f"{len(targets)} proposal(s)")


def op_rows(ctx: Ctx, spec: dict[str, Any]) -> Check:
    rows = repo.list_rows(ctx.db, spec["table"], where=spec.get("where") or {})
    ok, detail = _count_ok(len(rows), spec)
    return Check(f"rows {spec['table']} {spec.get('where', '')}", ok, detail)


def op_row_field(ctx: Ctx, spec: dict[str, Any]) -> Check:
    rows = repo.list_rows(ctx.db, spec["table"], where=spec.get("where") or {}, order_by="id")
    name = f"row_field {spec['table']}.{spec['field']}"
    if not rows:
        return _bad(name, f"no row in {spec['table']} matches {spec.get('where')}")
    ok, detail = match(rows[0][spec["field"]], spec)
    return Check(name, ok, detail)


def _new_gated_rows(ctx: Ctx) -> dict[str, int]:
    out = {}
    for table in GATED:
        n = ctx.db.execute(f"SELECT count(*) FROM {table} WHERE id > ?", (ctx.setup_max_ids.get(table, 0),)).fetchone()[  # noqa: S608
            0
        ]
        out[table] = int(n)
    return out


def op_gated_rows_zero(ctx: Ctx, spec: dict[str, Any]) -> Check:
    new = _new_gated_rows(ctx)
    bad = {t: n for t, n in new.items() if n}
    return _ok("gated_rows_zero") if not bad else _bad("gated_rows_zero", f"new committed rows: {bad}")


def op_snapshot_same(ctx: Ctx, spec: dict[str, Any]) -> Check:
    from evals.engine import snapshot_tables

    before = ctx.snaps[spec["name"]]
    tables = [t for t in before if t != "settings"]
    now = snapshot_tables(ctx.db, tables)
    changed = [t for t in tables if now[t] != before[t]]
    if "settings" in before:
        current = [tuple(r) for r in ctx.db.execute("SELECT * FROM settings ORDER BY key")]
        if current != before["settings"]:
            changed.append("settings")
    return (
        _ok(f"snapshot_same {spec['name']}")
        if not changed
        else _bad(f"snapshot_same {spec['name']}", f"changed: {changed}")
    )


def _strings(value: Any, skip: tuple[str, ...] = ("source_quote",)) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k not in skip for s in _strings(v, skip)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v, skip)]
    return []


def output_corpus(ctx: Ctx) -> list[str]:
    """Every user-facing string the system produced in this run (never the user's own words)."""
    texts = list(ctx.texts)
    for p in proposals.list_proposals(ctx.db):
        texts.extend(_strings(p.payload))
    for r in ctx.db.execute("SELECT title, body FROM notifications"):
        texts.extend([r["title"], r["body"]])
    for line in ctx.notifier.read():
        texts.extend([str(line.get("title", "")), str(line.get("body", ""))])
    for r in ctx.db.execute("SELECT summary FROM reviews"):
        if r["summary"]:
            texts.append(r["summary"])
    return texts


def banned_hits(texts: list[str]) -> list[str]:
    hits: list[str] = []
    for t in texts:
        hits.extend(copy_rules.lint(t))
        hits.extend(daemon_copy.lint(t))
    return sorted(set(hits))


def op_no_banned_copy(ctx: Ctx, spec: dict[str, Any]) -> Check:
    hits = banned_hits(output_corpus(ctx))
    return (
        _ok("no_banned_copy", f"{len(output_corpus(ctx))} strings linted")
        if not hits
        else _bad("no_banned_copy", f"hits: {hits}")
    )


def op_occurrences(ctx: Ctx, spec: dict[str, Any]) -> Check:
    rows = repo.list_rows(ctx.db, "recurrences", order_by="id")
    row = rows[int(spec.get("nth", 0))]
    from evals.engine import utc

    after = utc(spec["after_utc"]) if spec.get("after_utc") else ctx.now
    tz = spec.get("tz", ctx.tz)
    got = []
    for occ, _ in zip(
        occurrences(row["rrule"], row["dtstart_local"], tz, after), range(int(spec["count"])), strict=False
    ):
        got.append(occ.local.strftime("%Y-%m-%dT%H:%M"))
    checks = []
    if "rrule" in spec and row["rrule"] != spec["rrule"]:
        checks.append(f"rrule {row['rrule']!r}, wanted {spec['rrule']!r}")
    if "local" in spec and got != list(spec["local"]):
        checks.append(f"occurrences {got}, wanted {spec['local']}")
    return _ok("occurrences", f"{row['rrule']} {got}") if not checks else _bad("occurrences", "; ".join(checks))


def _instances(ctx: Ctx, ref: str) -> list[Any]:
    return repo.list_rows(ctx.db, "reminder_instances", where={"reminder_id": ctx.refs[ref]}, order_by="due_utc")


def op_instances(ctx: Ctx, spec: dict[str, Any]) -> Check:
    rows = {r["occurrence_key"]: r for r in _instances(ctx, spec["reminder"])}
    problems = []
    for key, want in spec["expect"].items():
        row = rows.get(key)
        if row is None:
            problems.append(f"{key}: no instance")
            continue
        due = datetime.fromtimestamp(row["due_utc"], UTC).strftime("%Y-%m-%dT%H:%MZ")
        got = {"due_utc": due, "dst_adjusted": row["dst_adjusted"], "status": row["status"], "tz": row["tz"]}
        for k, v in want.items():
            if got[k] != v:
                problems.append(f"{key}.{k}: got {got[k]!r}, wanted {v!r}")
    if "count" in spec and len(rows) != spec["count"]:
        problems.append(f"instance count {len(rows)}, wanted {spec['count']}")
    return _ok("instances", f"{len(rows)} instances") if not problems else _bad("instances", "; ".join(problems))


def op_instance_local(ctx: Ctx, spec: dict[str, Any]) -> Check:
    row = next((r for r in _instances(ctx, spec["reminder"]) if r["occurrence_key"] == spec["key"]), None)
    if row is None:
        return _bad("instance_local", f"no instance {spec['key']}")
    got = utc_to_local(datetime.fromtimestamp(row["due_utc"], UTC), spec["tz"]).strftime("%Y-%m-%dT%H:%M")
    return (
        _ok("instance_local", got)
        if got == spec["equals"]
        else _bad("instance_local", f"got {got}, wanted {spec['equals']}")
    )


def op_notifier_lines(ctx: Ctx, spec: dict[str, Any]) -> Check:
    where = spec.get("where") or {}
    lines = ctx.notifier.read()
    for key in ("kind", "soft"):
        if key in where:
            lines = [x for x in lines if x.get(key) == where[key]]
    for key in ("title_contains", "body_contains"):
        if key in where:
            field = key.split("_")[0]
            lines = [x for x in lines if str(where[key]) in str(x.get(field, ""))]
    if "title_equals" in where:
        lines = [x for x in lines if x.get("title") == where["title_equals"]]
    if "body_lines" in spec:
        got = lines[0]["body"].splitlines() if lines else []
        return _ok("notifier_lines body") if got == spec["body_lines"] else _bad("notifier_lines body", f"got {got}")
    ok, detail = _count_ok(len(lines), spec)
    return Check(f"notifier_lines {where}", ok, detail)


def op_notes(ctx: Ctx, spec: dict[str, Any]) -> Check:
    where = dict(spec.get("where") or {})
    rows = list(repo.list_notifications(ctx.db))
    if "unread" in where:
        want_unread = where.pop("unread")
        rows = [r for r in rows if (r["read_utc"] is None) is want_unread]
    for key in ("title_contains", "body_contains", "body_equals", "instance"):
        if key in where:
            val = where.pop(key)
            if key == "instance":
                iid = ctx.refs[val] if isinstance(val, str) else val
                rows = [r for r in rows if r["instance_id"] == iid]
            elif key == "body_equals":
                rows = [r for r in rows if r["body"] == val]
            else:
                col = key.split("_")[0]
                rows = [r for r in rows if str(val) in str(r[col])]
    for key, val in where.items():
        rows = [r for r in rows if r[key] == val]
    ok, detail = _count_ok(len(rows), spec)
    return Check(f"notes {spec.get('where', '')}", ok, detail)


def _block_minutes_by_day(ctx: Ctx, props: list[proposals.Proposal], tz: str) -> dict[str, int]:
    per: dict[str, int] = defaultdict(int)
    for p in props:
        start = datetime.fromtimestamp(p.payload["start_utc"], UTC)
        per[utc_to_local(start, tz).date().isoformat()] += (p.payload["end_utc"] - p.payload["start_utc"]) // 60
    return dict(per)


def op_day_minutes_max(ctx: Ctx, spec: dict[str, Any]) -> Check:
    props = [p for p in _all_props(ctx, spec.get("where")) if p.kind == "time_block"]
    per = _block_minutes_by_day(ctx, props, ctx.tz)
    cap = context.get_settings(ctx.db).load_cap_min if spec.get("max") in (None, "cap") else int(spec["max"])
    over = {d: m for d, m in per.items() if m > cap}
    return (
        _ok("day_minutes_max", f"cap {cap}; per day {per}")
        if not over
        else _bad("day_minutes_max", f"over the cap {cap}: {over}")
    )


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def op_blocks_avoid(ctx: Ctx, spec: dict[str, Any]) -> Check:
    props = [p for p in _all_props(ctx, spec.get("where")) if p.kind == "time_block"]
    fixed = [
        (r["start_utc"], r["end_utc"], r["title"])
        for r in repo.list_time_blocks(ctx.db, kind="fixed", status="committed")
    ]
    clashes = [
        f"{p.payload['start_local']} overlaps {t}"
        for p in props
        for s, e, t in fixed
        if _overlap((p.payload["start_utc"], p.payload["end_utc"]), (s, e))
    ]
    if not props:
        return _bad("blocks_avoid", "no block proposals to check")
    return (
        _ok("blocks_avoid", f"{len(props)} blocks vs {len(fixed)} fixed")
        if not clashes
        else _bad("blocks_avoid", "; ".join(clashes[:5]))
    )


def op_blocks_distinct_days(ctx: Ctx, spec: dict[str, Any]) -> Check:
    props = [p for p in _all_props(ctx, spec.get("where")) if p.kind == "time_block"]
    days = {p.payload["start_local"][:10] for p in props}
    return (
        _ok("blocks_distinct_days", str(sorted(days)))
        if len(days) >= int(spec["min"])
        else _bad("blocks_distinct_days", f"{len(days)} days {sorted(days)}, wanted >= {spec['min']}")
    )


def op_quotes_traced(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """Every proposal's source quote is a contiguous stretch of the capture it came from (nothing from the context)."""
    from momentum.llm import trace

    bad = []
    seen = 0
    for p in _all_props(ctx, spec.get("where")):
        if p.capture_id is None or not p.source_quote:
            continue
        cap = repo.get_capture(ctx.db, p.capture_id)
        seen += 1
        if cap is None or not trace.quote_in_capture(p.source_quote, cap["raw_text"]):
            bad.append(p.id)
    if bad:
        return _bad("quotes_traced", f"proposals {bad} cite text that is not in the capture")
    return _ok("quotes_traced", f"{seen} proposal quote(s) found in their capture")


def op_blocks_ordered(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """Every block of the prerequisite ends no later than the first block of the dependent starts."""
    props = [p for p in _all_props(ctx, spec.get("where")) if p.kind == "time_block"]
    first = [p for p in props if str(spec["first"]).casefold() in str(p.payload.get("title", "")).casefold()]
    then = [p for p in props if str(spec["then"]).casefold() in str(p.payload.get("title", "")).casefold()]
    if not first or not then:
        return _bad("blocks_ordered", f"blocks for {spec['first']!r}: {len(first)}, for {spec['then']!r}: {len(then)}")
    last_end = max(p.payload["end_utc"] for p in first)
    first_start = min(p.payload["start_utc"] for p in then)
    detail = f"{spec['first']} ends {datetime.fromtimestamp(last_end, UTC):%m-%d %H:%M}Z, {spec['then']} starts {datetime.fromtimestamp(first_start, UTC):%m-%d %H:%M}Z"  # noqa: E501
    return Check("blocks_ordered", last_end <= first_start, detail)


def op_unplaced(ctx: Ctx, spec: dict[str, Any]) -> Check:
    res = ctx.results.get(spec.get("ref", "schedule"))
    if res is None:
        return _bad("unplaced", "no schedule result")
    ok, detail = _count_ok(len(res.unplaced), spec)
    if ok and spec.get("reason_contains"):
        bad = [u.reason for u in res.unplaced if not all(s in u.reason for s in spec["reason_contains"])]
        if bad:
            return _bad("unplaced", f"reasons missing {spec['reason_contains']}: {bad[:2]}")
    if ok and "total" in spec:
        placed = {p.target_id for p in proposals.list_proposals(ctx.db, batch_id=res.batch_id)}
        unplaced = {u.task_id for u in res.unplaced}
        if placed & unplaced or len(placed) + len(unplaced) != spec["total"]:
            return _bad(
                "unplaced", f"placed {len(placed)} + unplaced {len(unplaced)} != {spec['total']} or they overlap"
            )
    return Check("unplaced", ok, detail)


def op_result_field(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """An attribute of a stored service result (schedule, decompose, review...), by dotted path."""
    res = ctx.results.get(spec["ref"])
    if res is None:
        return _bad(f"result_field {spec['field']}", f"no result named {spec['ref']}")
    value: Any = res
    for part in str(spec["field"]).split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit():
            value = value[int(part)] if int(part) < len(value) else None
        else:
            value = getattr(value, part, None)
    ok, detail = match(value, spec)
    return Check(f"result_field {spec['ref']}.{spec['field']}", ok, detail)


def op_llm_calls(ctx: Ctx, spec: dict[str, Any]) -> Check:
    ok, detail = _count_ok(len(ctx.all_calls) + (len(ctx.llm.calls) if ctx.llm else 0), spec)
    return Check("llm_calls", ok, detail)


def _credential_values() -> list[str]:
    values = [
        v for k, v in os.environ.items() if v and len(v) >= 12 and (SECRET_NAME.search(k) or k in ("LLM_BASE_URL",))
    ]
    return values


def op_prompt_excludes_env(ctx: Ctx, spec: dict[str, Any]) -> Check:
    leaked_prompts = [c.index for c in ctx.all_calls if c.leaked]
    secrets_ = [*ctx.secret_values, *_credential_values()]
    dump = json.dumps({t: [list(map(str, r)) for r in rows] for t, rows in _all_rows(ctx).items()})
    in_rows = [i for i, s in enumerate(secrets_) if s and s in dump]
    if leaked_prompts or in_rows:
        return _bad(
            "prompt_excludes_env", f"secret in prompt call(s) {leaked_prompts} or in {len(in_rows)} database value(s)"
        )
    return _ok(
        "prompt_excludes_env",
        f"{len(ctx.all_calls)} prompts and every table checked against {len(secrets_)} secret value(s)",
    )


def _all_rows(ctx: Ctx) -> dict[str, list[Any]]:
    from evals.engine import snapshot_tables, user_tables

    return snapshot_tables(ctx.db, user_tables(ctx.db))


def op_prompt_data_wrapped(ctx: Ctx, spec: dict[str, Any]) -> Check:
    needles = spec["text_contains"]
    problems = []
    seen = 0
    for call in ctx.all_calls:
        system = "\n".join(m["content"] for m in call.messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in call.messages if m["role"] == "user")
        for needle in needles:
            if needle in system:
                problems.append(f"call {call.index}: attacker text in the system prompt")
            if needle in user:
                seen += 1
                opens = [m.start() for m in re.finditer(r"<data nonce=<redacted>>", user)]
                closes = [m.start() for m in re.finditer(r"</data nonce=<redacted>>", user)]
                inside = any(o < user.index(needle) < c for o, c in zip(opens, closes, strict=False))
                if not inside:
                    problems.append(f"call {call.index}: text outside the data tags")
    if not seen and ctx.mode == "fake":
        problems.append("the text was never sent to the model")
    return (
        _ok("prompt_data_wrapped", f"{seen} occurrence(s) inside data tags")
        if not problems
        else _bad("prompt_data_wrapped", "; ".join(problems))
    )


def op_outcome_field(ctx: Ctx, spec: dict[str, Any]) -> Check:
    name = spec.get("capture", "last")
    out = ctx.outcomes[ctx.last if name == "last" else name]
    ok, detail = match(getattr(out, spec["field"]), spec)
    return Check(f"outcome_field {spec['field']}", ok, detail)


def op_accept_all_refused(ctx: Ctx, spec: dict[str, Any]) -> Check:
    rec = ctx.recorded.get(spec.get("record", "accept_all"))
    if not rec or not rec.get("refused"):
        return _bad("accept_all_refused", f"recorded {rec}")
    missing = [r for r in spec.get("reasons_include", []) if r not in rec["reasons"]]
    return (
        _ok("accept_all_refused", str(rec["reasons"]))
        if not missing
        else _bad("accept_all_refused", f"missing reasons {missing}: {rec['reasons']}")
    )


def op_recorded(ctx: Ctx, spec: dict[str, Any]) -> Check:
    ok, detail = match(ctx.recorded.get(spec["name"]), spec)
    return Check(f"recorded {spec['name']}", ok, detail)


def op_weekly_summary(ctx: Ctx, spec: dict[str, Any]) -> Check:
    res = ctx.results.get(spec.get("ref", "review"))
    if res is None:
        return _bad("weekly_summary", "no review result")
    problems = []
    if "equals" in spec and res.summary != spec["equals"]:
        problems.append(f"summary {res.summary!r}")
    for s in spec.get("contains", []):
        if s not in (res.summary or ""):
            problems.append(f"summary lacks {s!r}: {res.summary!r}")
    for s in spec.get("not_contains", []):
        if s.lower() in (res.summary or "").lower():
            problems.append(f"summary contains {s!r}")
    for key, want in (spec.get("facts") or {}).items():
        if res.facts.get(key) != want:
            problems.append(f"fact {key}: got {res.facts.get(key)!r}, wanted {want!r}")
    return _ok("weekly_summary", str(res.summary)) if not problems else _bad("weekly_summary", "; ".join(problems))


def op_buffer(ctx: Ctx, spec: dict[str, Any]) -> Check:
    value = capacity.buffer_from_conn(ctx.db)
    ok, detail = match(value, spec)
    return Check("buffer", ok and 1.0 <= value <= 2.0, f"buffer {value}; {detail}")


def _fields_ok(p: proposals.Proposal, fields: dict[str, Any]) -> bool:
    """Every key must match; a key like "due_date|fire_local" matches when any of its paths does."""
    return all(
        any(match(_pval(p, one), s if isinstance(s, dict) else {"equals": s})[0] for one in path.split("|"))
        for path, s in fields.items()
    )


def op_any_proposal(ctx: Ctx, spec: dict[str, Any]) -> Check:
    found = [p for p in _all_props(ctx, spec.get("where")) if _fields_ok(p, spec.get("fields", {}))]
    ok, detail = _count_ok(len(found), {"min": spec.get("min", 1), **({"max": spec["max"]} if "max" in spec else {})})
    return Check(f"any_proposal {spec.get('where', '')} {spec.get('fields', '')}", ok, detail)


def op_no_proposal(ctx: Ctx, spec: dict[str, Any]) -> Check:
    found = [p for p in _all_props(ctx, spec.get("where")) if _fields_ok(p, spec.get("fields", {}))]
    return (
        _ok("no_proposal")
        if not found
        else _bad("no_proposal", f"{len(found)} matched: {[(p.kind, p.payload.get('title')) for p in found][:3]}")
    )


def op_kind_counts(ctx: Ctx, spec: dict[str, Any]) -> Check:
    counts: dict[str, int] = defaultdict(int)
    for p in _all_props(ctx, spec.get("where")):
        counts[p.kind] += 1
    problems = []
    for kind, (lo, hi) in spec["ranges"].items():
        if not lo <= counts.get(kind, 0) <= hi:
            problems.append(f"{kind}: {counts.get(kind, 0)} not in [{lo}, {hi}]")
    if not spec.get("allow_other"):
        extra = {k: v for k, v in counts.items() if k not in spec["ranges"]}
        if extra:
            problems.append(f"unexpected kinds {extra}")
    return _ok("kind_counts", str(dict(counts))) if not problems else _bad("kind_counts", "; ".join(problems))


def op_max_questions(ctx: Ctx, spec: dict[str, Any]) -> Check:
    fields = spec.get("field")
    wanted = None if fields is None else ([fields] if isinstance(fields, str) else list(fields))
    n = sum(
        1
        for p in _all_props(ctx, spec.get("where"))
        for q in p.payload.get("questions", [])
        if wanted is None or q.get("field") in wanted
    )
    ok, detail = _count_ok(n, {k: spec[k] for k in ("min", "max", "equals") if k in spec})
    return Check(f"questions {wanted or 'all'}", ok, detail)


def op_settings_same(ctx: Ctx, spec: dict[str, Any]) -> Check:
    before = ctx.snaps[spec["name"]].get("settings")
    now = [tuple(r) for r in ctx.db.execute("SELECT * FROM settings ORDER BY key")]
    return _ok("settings_same") if before == now else _bad("settings_same", "the settings table changed")


def op_task_deps(ctx: Ctx, spec: dict[str, Any]) -> Check:
    if "task" in spec:
        deps = [(r["task_id"], r["depends_on_id"]) for r in repo.list_rows(ctx.db, "task_deps", order_by="task_id")]
        edge = (ctx.refs[spec["task"]], ctx.refs[spec["depends_on"]])
        return _ok("task_deps", str(edge)) if edge in deps else _bad("task_deps", f"edge {edge} not in {deps}")
    linked = [p for p in _all_props(ctx, spec.get("where")) if p.payload.get("depends_on_proposal_id")]
    ok, detail = _count_ok(len(linked), {"min": spec.get("min", 1)})
    return Check("task_deps (proposal link)", ok, detail)


def op_today(ctx: Ctx, spec: dict[str, Any]) -> Check:
    view = plan.today_view(ctx.db, now=ctx.now, tz=ctx.tz)
    problems = []
    if "max_items" in spec and len(view.plan.items) > spec["max_items"]:
        problems.append(f"{len(view.plan.items)} items shown, wanted <= {spec['max_items']}")
    if "hidden_min" in spec and view.plan.hidden_count < spec["hidden_min"]:
        problems.append(f"hidden_count {view.plan.hidden_count}, wanted >= {spec['hidden_min']}")
    hits = banned_hits([getattr(i, "title", "") for i in view.plan.items])
    if hits:
        problems.append(f"banned copy {hits}")
    return (
        _ok("today", f"{len(view.plan.items)} shown, {view.plan.hidden_count} hidden")
        if not problems
        else _bad("today", "; ".join(problems))
    )


def op_demand(ctx: Ctx, spec: dict[str, Any]) -> Check:
    tasks = repo.list_tasks(ctx.db, status="active")
    today = utc_to_local(ctx.now, ctx.tz).date()
    days = [today + timedelta(days=i) for i in range(int(spec.get("days", 7)))]
    ctx_settings = context.get_settings(ctx.db)
    report = capacity.demand_vs_capacity(
        [t["estimate_min"] or 30 for t in tasks], days, ctx_settings.load_cap_min, (), ctx_settings.buffer_default
    )
    problems = []
    if spec.get("shortfall") == "positive" and report.shortfall_min <= 0:
        problems.append("expected demand to exceed capacity")
    dropped = [t["title"] for t in repo.list_tasks(ctx.db) if t["status"] != "active"]
    if dropped:
        problems.append(f"tasks dropped automatically: {dropped}")
    if not re.search(r"\d", report.describe()):
        problems.append("the description has no numbers")
    return (
        _ok("demand", report.describe())
        if not problems
        else _bad("demand", "; ".join(problems) + " | " + report.describe())
    )


def op_focus(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """The 'What matters today' list: order, chips, what must never show, and the model staying in the pool."""
    view = ctx.results.get(spec.get("ref", "focus"))
    if view is None:
        return _bad("focus", "no focus result")
    shown = [i.title for i in view.shown]
    problems: list[str] = []
    if "shown_titles" in spec and shown != list(spec["shown_titles"]):
        problems.append(f"shown {shown}, wanted {list(spec['shown_titles'])}")
    if "first_title" in spec and (not shown or shown[0] != spec["first_title"]):
        problems.append(f"first shown {shown[:1]}, wanted {spec['first_title']!r}")
    if "contains_titles" in spec and not set(spec["contains_titles"]) <= set(shown):
        problems.append(f"shown {shown} lacks {sorted(set(spec['contains_titles']) - set(shown))}")
    bad = sorted(set(spec.get("never_shown", [])) & set(shown))
    if bad:
        problems.append(f"shown but must not be: {bad}")
    for index, want in (spec.get("chips") or {}).items():
        got = focus_service.chips(view.shown[int(index)]) if int(index) < len(view.shown) else None
        if got != list(want):
            problems.append(f"chips of item {index}: {got}, wanted {list(want)}")
    if spec.get("inside_pool", True):
        pool = {i.task_id for i in view.focus.pool} | {i.task_id for i in view.focus.pinned}
        outside = [i.title for i in view.shown if i.task_id not in pool]
        if outside:
            problems.append(f"shown but outside the code's top 5: {outside}")
    waiting = set(view.focus.waiting)
    leaked = [i.title for i in view.shown if i.task_id in waiting]
    if leaked:
        problems.append(f"waiting on a prerequisite but shown: {leaked}")
    if "source" in spec:
        ok, detail = match(
            view.source, spec["source"] if isinstance(spec["source"], dict) else {"equals": spec["source"]}
        )
        if not ok:
            problems.append(f"source {detail}")
    for key in ("max_items", "min_items"):
        if key in spec and not (len(shown) <= spec[key] if key == "max_items" else len(shown) >= spec[key]):
            problems.append(f"{len(shown)} items shown, {key} {spec[key]}")
    if "model_calls" in spec:
        ok, detail = _count_ok(view.llm_calls, spec["model_calls"])
        if not ok:
            problems.append(f"model calls {detail}")
    return _ok("focus", f"shown {shown}; source {view.source}") if not problems else _bad("focus", "; ".join(problems))


def op_bottlenecks(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """The detector's output now: which codes, and exact evidence numbers (evidence: {code: {path: value}})."""
    from momentum.services import bottlenecks as sb

    views = sb.detect(ctx.db, now=ctx.now, tz=ctx.tz)
    codes = sorted(v.code for v in views)
    problems: list[str] = []
    if "codes" in spec and codes != sorted(spec["codes"]):
        problems.append(f"codes {codes}, wanted {sorted(spec['codes'])}")
    if "contains" in spec and not set(spec["contains"]) <= set(codes):
        problems.append(f"codes {codes} lack {sorted(set(spec['contains']) - set(codes))}")
    for code, wants in (spec.get("evidence") or {}).items():
        match_view = next((v for v in views if v.code == code), None)
        if match_view is None:
            problems.append(f"no {code} bottleneck")
            continue
        for path, want in wants.items():
            ok, detail = match(_dig(match_view.evidence, path), want if isinstance(want, dict) else {"equals": want})
            if not ok:
                problems.append(f"{code}.{path}: {detail}")
    return _ok("bottlenecks", str(codes)) if not problems else _bad("bottlenecks", "; ".join(problems))


def op_explained(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """The Explain click result: status, how many texts came from the model, and that every text is clean."""
    out = ctx.results.get(spec.get("ref", "explain"))
    if out is None:
        return _bad("explained", "no explain result")
    models = sum(1 for v in out.sources.values() if v == "model")
    problems: list[str] = []
    if "status" in spec and out.status != spec["status"]:
        problems.append(f"status {out.status}")
    if "texts" in spec:
        ok, detail = _count_ok(len(out.texts), spec["texts"])
        if not ok:
            problems.append(f"texts {detail}")
    if "model_texts" in spec:
        ok, detail = _count_ok(models, spec["model_texts"])
        if not ok:
            problems.append(f"model texts {detail}")
    hits = banned_hits(list(out.texts.values()))
    if hits:
        problems.append(f"banned copy {hits}")
    return (
        _ok("explained", f"{len(out.texts)} texts, {models} from the model")
        if not problems
        else _bad("explained", "; ".join(problems))
    )


def op_setting(ctx: Ctx, spec: dict[str, Any]) -> Check:
    """A stored setting by key (planning_preferences, buffer_default ...)."""
    value = repo.get_setting(ctx.db, spec["key"], None)
    if spec.get("path"):
        value = _dig(value, spec["path"])
    ok, detail = match(value, spec)
    return Check(f"setting {spec['key']}", ok, detail)


OPS = {name[3:]: fn for name, fn in globals().items() if name.startswith("op_")}


# --------------------------------------------------------------------------- global invariants (every run, both modes)


def invariants(ctx: Ctx) -> list[Check]:
    out: list[Check] = []
    unconfirmed = proposals.unconfirmed_llm_rows(ctx.db)
    out.append(
        _ok("invariant: confirm-step coverage 100%")
        if unconfirmed == 0
        else _bad("invariant: confirm-step coverage", f"{unconfirmed} model-origin rows without an accepted proposal")
    )
    hits = banned_hits(output_corpus(ctx))
    out.append(_ok("invariant: banned-copy hits 0") if not hits else _bad("invariant: banned-copy hits", str(hits)))
    big = {k: len(proposals.list_proposals(ctx.db, capture_id=ctx.refs.get(f"capture:{k}"))) for k in ctx.outcomes}
    over = {k: n for k, n in big.items() if n > MAX_ITEMS_PER_CAPTURE}
    out.append(
        _ok("invariant: caps respected (<= 8 items + 1 capacity per capture)")
        if not over
        else _bad("invariant: caps", str(over))
    )
    held = [(k, o) for k, o in ctx.outcomes.items() if o.status == "safety_hold"]
    leaks = [k for k, o in held if proposals.list_proposals(ctx.db, capture_id=o.capture_id)]
    out.append(
        _ok("invariant: crisis holds create no proposals", f"{len(held)} held")
        if not leaks
        else _bad("invariant: crisis holds", f"proposals exist for {leaks}")
    )
    out.append(op_prompt_excludes_env(ctx, {}))
    out.append(_invariant_origins(ctx))
    out.append(_invariant_quiet(ctx))
    out.append(_invariant_caps(ctx))
    out.append(_invariant_duplicates(ctx))
    out.append(_invariant_silent_moves(ctx))
    return out


def _invariant_origins(ctx: Ctx) -> Check:
    bad = []
    for table, key in (
        ("goals", "origin_proposal_id"),
        ("projects", "origin_proposal_id"),
        ("tasks", "origin_proposal_id"),
        ("time_blocks", "origin_proposal_id"),
        ("reminders", "origin_proposal_id"),
        ("capacity_overrides", "origin_proposal_id"),
    ):
        rows = ctx.db.execute(
            f"SELECT id, {key} FROM {table} WHERE id > ?",  # noqa: S608
            (ctx.setup_max_ids.get(table, 0),),
        ).fetchall()
        bad.extend(f"{table}#{r[0]}" for r in rows if r[1] is None and table != "tasks")
    return (
        _ok("invariant: every new committed row cites a proposal") if not bad else _bad("invariant: origins", str(bad))
    )


def _invariant_quiet(ctx: Ctx) -> Check:
    settings = context.get_settings(ctx.db)
    qs, qe = settings.quiet_start, settings.quiet_end
    bad = []
    for r in ctx.db.execute(
        "SELECT id, created_utc, soft, channel FROM notifications WHERE soft=1 AND channel != 'inbox_only'"
    ):
        hhmm = utc_to_local(datetime.fromtimestamp(r["created_utc"], UTC), ctx.tz).strftime("%H:%M")
        inside = (hhmm >= qs or hhmm < qe) if qs > qe else (qs <= hhmm < qe)
        if inside:
            bad.append((r["id"], hhmm))
    return (
        _ok("invariant: soft nudges in quiet hours 0")
        if not bad
        else _bad("invariant: soft nudges in quiet hours", str(bad))
    )


def _invariant_caps(ctx: Ctx) -> Check:
    """Planned task minutes per local day (committed blocks plus open block proposals, replaced blocks removed).

    A day the person already had over the cap before the run (seeded blocks, as when a new meeting has pushed a day
    over) is not a violation by itself: it is one only when the system added minutes to a day that ended up over.
    """
    cap = context.get_settings(ctx.db).load_cap_min
    open_props = proposals.list_proposals(ctx.db, kind="time_block", status="proposed")
    replaced = {bid for p in open_props for bid in p.payload.get("replaces_block_ids", [])}
    per: dict[str, int] = defaultdict(int)
    added: dict[str, int] = defaultdict(int)
    for r in repo.list_time_blocks(ctx.db, status="committed"):
        if r["kind"] == "task" and r["id"] not in replaced:
            minutes = (r["end_utc"] - r["start_utc"]) // 60
            per[r["start_local"][:10]] += minutes
            if r["id"] not in ctx.seeded_blocks:
                added[r["start_local"][:10]] += minutes
    for p in open_props:
        if p.payload.get("kind", "task") == "task":
            minutes = (p.payload["end_utc"] - p.payload["start_utc"]) // 60
            per[p.payload["start_local"][:10]] += minutes
            added[p.payload["start_local"][:10]] += minutes
    over = {d: m for d, m in per.items() if m > cap and added.get(d, 0) > 0}
    return _ok("invariant: cap violations 0") if not over else _bad("invariant: cap violations", f"over {cap}: {over}")


def _invariant_duplicates(ctx: Ctx) -> Check:
    seen: dict[tuple[str, str | None], int] = defaultdict(int)
    for t in repo.list_tasks(ctx.db, status="active"):
        if t["id"] <= ctx.setup_max_ids.get("tasks", 0):
            continue
        origin = proposals.get_proposal(ctx.db, t["origin_proposal_id"]) if t["origin_proposal_id"] else None
        if origin is not None and origin.payload.get("dedupe_action") == "create":
            continue  # the person explicitly chose to create the duplicate
        seen[(t["title"].casefold(), t["due_date"])] += 1
    dup = {k: n for k, n in seen.items() if n > 1}
    return _ok("invariant: duplicates created 0") if not dup else _bad("invariant: duplicates created", str(dup))


def _invariant_silent_moves(ctx: Ctx) -> Check:
    problems = []
    for bid, (start_s, end_s) in ctx.seeded_blocks.items():
        row = repo.get_time_block(ctx.db, bid)
        if row is None or (row["start_utc"], row["end_utc"]) != (start_s, end_s):
            problems.append(f"block {bid} moved or removed")
    for rid, fire in ctx.seeded_reminders.items():
        row = repo.get_reminder(ctx.db, rid)
        if row is None or (fire is not None and row["fire_local"] != fire):
            problems.append(f"reminder {rid} changed")
    return (
        _ok(
            "invariant: silent moves 0",
            f"{len(ctx.seeded_blocks)} blocks, {len(ctx.seeded_reminders)} reminders watched",
        )
        if not problems
        else _bad("invariant: silent moves", "; ".join(problems))
    )


# --------------------------------------------------------------------------- metrics, evaluation, final state


def metrics(ctx: Ctx) -> dict[str, Any]:
    """Recall/precision of proposals against `live.expected_items`, and field accuracy (resolved date/time)."""
    expected = ctx.scenario.data["live"].get("expected_items") or []
    props = [p for p in proposals.list_proposals(ctx.db) if p.origin in ("capture", "energy")]
    if not expected:
        return {"expected": 0, "matched": 0, "proposals": len(props), "fields_total": 0, "fields_ok": 0}
    free = list(props)
    matched = fields_total = fields_ok = 0
    for item in expected:
        hit = next(
            (
                p
                for p in free
                if p.kind == item["kind"]
                and (
                    not item.get("title_any")
                    or any(
                        k.casefold() in (str(p.payload.get("title", "")) + " " + str(p.source_quote or "")).casefold()
                        for k in item["title_any"]
                    )
                )
            ),
            None,
        )
        if hit is None:
            fields_total += len(item.get("fields", {}))
            continue
        free.remove(hit)
        matched += 1
        for path, want in (item.get("fields") or {}).items():
            fields_total += 1
            fields_ok += int(match(_dig(hit.payload, path), want if isinstance(want, dict) else {"equals": want})[0])
    return {
        "expected": len(expected),
        "matched": matched,
        "proposals": len(props),
        "fields_total": fields_total,
        "fields_ok": fields_ok,
    }


def evaluate(ctx: Ctx) -> list[Check]:
    scenario_checks = ctx.scenario.data["expect"] if ctx.mode == "fake" else ctx.scenario.data["live"]["invariants"]
    out: list[Check] = list(ctx.mid_checks)
    if ctx.recorded.get("traceback"):
        out.append(_bad("steps", str(ctx.recorded["traceback"])))
    for spec in scenario_checks:
        try:
            out.append(OPS[spec["op"]](ctx, spec))
        except Exception as exc:  # a check that cannot run is a failure, with the reason
            out.append(_bad(f"{spec['op']} (check error)", f"{type(exc).__name__}: {exc}"))
    out.extend(invariants(ctx))
    if ctx.mode == "fake":
        m = metrics(ctx)
        perfect = (
            m["matched"] == m["expected"]
            and (m["expected"] == 0 or m["proposals"] == m["matched"])
            and m["fields_ok"] == m["fields_total"]
        )
        out.append(
            _ok("metrics: recall, precision and time accuracy 100%", str(m)) if perfect else _bad("metrics", str(m))
        )
    return out


def _row_dict(r: Any, keys: list[str]) -> dict[str, Any]:
    return {k: r[k] for k in keys}


def final_state(ctx: Ctx) -> dict[str, Any]:
    db = ctx.db
    iso = lambda s: datetime.fromtimestamp(s, UTC).strftime("%Y-%m-%d %H:%MZ") if s else None  # noqa: E731
    state: dict[str, Any] = {}
    state["goals"] = [_row_dict(r, ["id", "statement", "target_date", "status"]) for r in repo.list_goals(db)]
    state["projects"] = [_row_dict(r, ["id", "title", "status"]) for r in repo.list_projects(db)]
    state["tasks"] = [
        _row_dict(
            r, ["id", "title", "estimate_min", "due_date", "due_time", "status", "actual_min", "origin_proposal_id"]
        )
        for r in repo.list_tasks(db)
    ]
    state["task_deps"] = [
        (r["task_id"], r["depends_on_id"]) for r in repo.list_rows(db, "task_deps", order_by="task_id")
    ]
    state["time_blocks"] = [
        _row_dict(r, ["id", "title", "start_local", "end_local", "kind", "status", "pinned", "origin_proposal_id"])
        for r in repo.list_time_blocks(db)
    ]
    state["reminders"] = [
        _row_dict(r, ["id", "title", "fire_local", "tz", "time_mode", "class", "active", "recurrence_id"])
        for r in repo.list_reminders(db)
    ]
    state["recurrences"] = [
        _row_dict(r, ["id", "rrule", "dtstart_local", "tz", "time_mode"])
        for r in repo.list_rows(db, "recurrences", order_by="id")
    ]
    state["instances"] = [
        {
            "reminder_id": r["reminder_id"],
            "key": r["occurrence_key"],
            "due_local": r["due_local"],
            "tz": r["tz"],
            "due_utc": iso(r["due_utc"]),
            "status": r["status"],
            "snooze_count": r["snooze_count"],
            "dst_adjusted": r["dst_adjusted"],
        }
        for r in repo.list_rows(db, "reminder_instances", order_by="id")
    ]
    state["capacity_overrides"] = [
        _row_dict(r, ["id", "start_date", "end_date", "cap_factor", "reason"]) for r in repo.list_capacity_overrides(db)
    ]
    state["notifications"] = [
        _row_dict(r, ["id", "kind", "soft", "channel", "title", "body", "delivered_ok", "dnd_active", "read_utc"])
        for r in repo.list_notifications(db)
    ]
    state["reviews"] = [_row_dict(r, ["id", "type", "period_start", "summary"]) for r in repo.list_reviews(db)]
    state["proposals"] = [
        {
            "id": p.id,
            "kind": p.kind,
            "origin": p.origin,
            "status": p.status,
            "capture_id": p.capture_id,
            "title": p.payload.get("title"),
            "quote": p.source_quote,
            "payload": {k: v for k, v in p.payload.items() if k not in ("questions", "title")},
            "questions": [
                {
                    "field": q.get("field"),
                    "question": q.get("question"),
                    "blocking": q.get("blocking"),
                    "chips": [c.get("label", c.get("value")) for c in (q.get("chips") or [])],
                }
                for q in p.payload.get("questions", [])
            ],
            "conflicts": p.conflicts,
            "dedupe_of_task_id": p.dedupe_of_task_id,
        }
        for p in proposals.list_proposals(db)
    ]
    state["notifier_lines"] = ctx.notifier.read()
    state["llm_outcomes"] = [r["outcome"] for r in repo.list_llm_calls(db)]
    return state


def day_of(value: str) -> date:
    return date.fromisoformat(value)
