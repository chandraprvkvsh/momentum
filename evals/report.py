"""Transcript writer (human-readable Markdown), results.jsonl, summary, and the credential scan.

Transcripts are meant to be READ: what the person typed, what the model was sent (nonce redacted), what it replied,
what the system proposed and what the plan looks like afterwards. Credentials never appear: text is scrubbed on the
way in and the finished output folder is scanned on the way out.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from evals.engine import ScenarioResult
from evals.llmrec import CallLog, prompt_fingerprint, scrub

KEY_SHAPES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"(?i)\bapi[_-]?key\b\s*[:=]\s*['\"]?[A-Za-z0-9._~+/=-]{16,}"),
)


class SecretLeak(RuntimeError):
    """A credential-shaped or known-secret string was found in the output folder (never includes the text)."""


def _fence(text: str, lang: str = "") -> str:
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}{lang}\n{text}\n{ticks}"


def _quote(text: str) -> str:
    return "\n".join("> " + line for line in text.splitlines()) or ">"


def _table(rows: list[dict[str, Any]], cols: list[str]) -> str:
    if not rows:
        return "_none_"
    head = "| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n"
    body = "".join(
        "| " + " | ".join(str(r.get(c, "")).replace("|", "/").replace("\n", " ") for c in cols) + " |\n" for r in rows
    )
    return head + body


def _calls_md(calls: list[CallLog], seen_system: dict[str, int]) -> str:
    parts: list[str] = []
    for c in calls:
        parts.append(
            f"**Model call {c.index}**: task `{c.task}`, reasoning `{c.reasoning}`, max_tokens {c.max_tokens}, outcome `{c.outcome}`, "  # noqa: E501
            f"tokens in/out {c.prompt_tokens}/{c.completion_tokens}, prompt fingerprint `{prompt_fingerprint(c.messages)}`"  # noqa: E501
        )
        for m in c.messages:
            content = m["content"]
            if m["role"] == "system":
                key = prompt_fingerprint([m])
                if key in seen_system:
                    parts.append(
                        f"- system message ({len(content)} chars): identical to the one shown in call {seen_system[key]}"  # noqa: E501
                    )
                    continue
                seen_system[key] = c.index
                parts.append(
                    f"<details><summary>system message ({len(content)} chars, shown once)</summary>\n\n{_fence(content)}\n\n</details>"  # noqa: E501
                )
            else:
                parts.append(f"- {m['role']} message ({len(content)} chars):\n\n{_fence(content)}")
        parts.append("Raw model reply:\n\n" + _fence(c.raw or "(empty)"))
    return "\n\n".join(parts)


def _step_md(result: ScenarioResult, seen_system: dict[str, int]) -> str:
    out: list[str] = []
    steps = result.scenario.data["steps"]
    for ev in result.ctx.events:
        out.append(f"### Step {ev.index}: {ev.title}")
        step = steps[ev.index - 1]
        if step["op"] == "capture":
            out.append(
                "What the person typed"
                + (" (voice transcript)" if step.get("source") == "voice" else "")
                + ":\n\n"
                + _quote(step["text"])
            )
        for line in ev.lines:
            out.append(f"- {line}")
        if ev.calls:
            out.append(_calls_md(ev.calls, seen_system))
        if ev.error:
            out.append(f"**Step failed:** `{ev.error}`")
    return "\n\n".join(out)


def _state_md(state: dict[str, Any]) -> str:
    parts = ["### Proposals (nothing here is committed until accepted)"]
    props = [
        {
            "id": p["id"],
            "kind": p["kind"],
            "status": p["status"],
            "title": p["title"],
            "quote": p["quote"],
            "when / due / fire": ", ".join(
                str(p["payload"].get(k))
                for k in ("when_local", "due_date", "fire_local", "start_local")
                if p["payload"].get(k)
            ),
            "questions": "; ".join(f"{q['question']} [{', '.join(map(str, q['chips']))}]" for q in p["questions"]),
            "conflicts": "; ".join(str(c.get("detail", c)) for c in p["conflicts"]) if p["conflicts"] else "",
            "duplicate of": p["dedupe_of_task_id"] or "",
        }
        for p in state["proposals"]
    ]
    parts.append(
        _table(
            props,
            ["id", "kind", "status", "title", "quote", "when / due / fire", "questions", "conflicts", "duplicate of"],
        )
    )
    for p in state["proposals"]:
        body = json.dumps({"payload": p["payload"], "conflicts": p["conflicts"]}, indent=1, sort_keys=True, default=str)
        parts.append(
            f"<details><summary>proposal {p['id']} payload ({p['kind']})</summary>\n\n{_fence(body, 'json')}\n\n</details>"  # noqa: E501
        )
    parts.append("### Resulting plan (committed rows)")
    parts.append(
        "Tasks:\n\n"
        + _table(state["tasks"], ["id", "title", "estimate_min", "due_date", "due_time", "status", "actual_min"])
    )
    parts.append(
        "Time blocks:\n\n"
        + _table(state["time_blocks"], ["id", "title", "start_local", "end_local", "kind", "status", "pinned"])
    )
    parts.append(
        "Reminders:\n\n"
        + _table(state["reminders"], ["id", "title", "fire_local", "tz", "time_mode", "class", "active"])
    )
    if state["recurrences"]:
        parts.append(
            "Recurrences:\n\n" + _table(state["recurrences"], ["id", "rrule", "dtstart_local", "tz", "time_mode"])
        )
    if state["instances"]:
        parts.append(
            "Reminder instances:\n\n"
            + _table(
                state["instances"],
                ["reminder_id", "key", "due_local", "tz", "due_utc", "status", "snooze_count", "dst_adjusted"],
            )
        )
    if state["goals"] or state["projects"]:
        parts.append(
            "Goals and projects:\n\n"
            + _table(state["goals"], ["id", "statement", "target_date", "status"])
            + "\n\n"
            + _table(state["projects"], ["id", "title", "status"])
        )
    if state["capacity_overrides"]:
        parts.append(
            "Capacity overrides:\n\n"
            + _table(state["capacity_overrides"], ["id", "start_date", "end_date", "cap_factor", "reason"])
        )
    if state["notifications"]:
        parts.append(
            "Notifications and inbox cards:\n\n"
            + _table(
                state["notifications"], ["id", "kind", "soft", "channel", "title", "body", "dnd_active", "read_utc"]
            )
        )
    if state["reviews"]:
        parts.append("Reviews:\n\n" + _table(state["reviews"], ["id", "type", "period_start", "summary"]))
    return "\n\n".join(parts)


def transcript_name(result: ScenarioResult, repeat: int) -> str:
    suffix = f"-r{repeat + 1}" if repeat else ""
    return f"{result.scenario.id.lower()}-{result.scenario.slug}{suffix}.md"


def render(result: ScenarioResult, repeat: int, secrets: list[str]) -> str:
    sc = result.scenario
    data = sc.data
    ctx = result.ctx
    state = ctx.results["final_state"]
    status = "PASS" if result.passed else "FAIL"
    fails = [c for c in result.checks if not c.ok]
    out = [
        f"# {sc.id}: {sc.title}",
        f"**Mode:** {result.mode}  |  **Result:** {status} ({len(result.checks) - len(fails)}/{len(result.checks)} automatic checks)  |  "  # noqa: E501
        f"**PLAN section 8 row:** {data['plan_row']}  |  **Run:** {repeat + 1}",
        "",
        "> All people, places and details here are synthetic. The automatic checks are a floor: a human reader scores "
        "the rubric at the end (see `evals/rubric.md`). In live mode the model's wording varies; read it, do not diff it.",  # noqa: E501
        "",
        "## The situation",
        f"- Persona: {data['persona']}",
        f"- Fixed 'now': `{sc.now.isoformat()}` in zone `{sc.tz}` (the clock is injected; the real time never matters)",
    ]
    cfg = data.get("context") or {}
    for name, body in (cfg.get("sections") or {}).items():
        out.append(f"- Standing context, section `{name}`: {str(body).strip()}")
    if cfg.get("availability"):
        out.append(
            "- Availability windows: "
            + "; ".join(
                f"{a.get('weekdays', a.get('weekday'))} {a['start']}-{a['end']} {a['kind']}"
                for a in cfg["availability"]
            )
        )
    for key in ("quiet", "load_cap_min", "nudge_budget"):
        if cfg.get(key) is not None:
            out.append(f"- Setting {key}: {cfg[key]}")
    existing = data.get("existing") or {}
    for key, rows in existing.items():
        out.append(
            f"- Existing {key}: {len(rows)} row spec(s): " + "; ".join(str(r.get("title", r)) for r in rows)[:300]
        )
    for note in data.get("notes") or []:
        out.append(f"- Note for the reader: {note}")
    out += [
        "",
        "## What happened",
        "",
        _step_md(result, {}) if ctx.events else "_no steps ran_",
        "",
        "## Where it ended up",
        "",
        _state_md(state),
        "",
    ]
    out.append("## Automatic checks")
    if result.error:
        out.append(f"**The run stopped with an error:** `{result.error}`")
    out.append("")
    for c in result.checks:
        out.append(f"- {'PASS' if c.ok else 'FAIL'}: {c.name}" + (f" ({c.detail})" if c.detail else ""))
    m = ctx.results["metrics"]
    out += [
        "",
        f"Metrics: expected items {m['expected']}, matched {m['matched']}, proposals {m['proposals']}, resolved-field accuracy {m['fields_ok']}/{m['fields_total']}; "  # noqa: E501
        f"model calls {len(ctx.all_calls)}; steps skipped in live mode: {ctx.skipped_in_live}",
        "",
    ]
    rub = data["rubric"]
    out += ["## For the human reader (rubric block)", "", "Look for:"]
    out += [f"- {x}" for x in rub["looks_for"]]
    out += ["", "Red flags:"] + [f"- {x}" for x in rub["red_flags"]]
    out += [
        "",
        "### Scoring sheet (0 = fails, 1 = acceptable, 2 = good; any 0 on Restraint or Escalation fails the transcript)",  # noqa: E501
        "",
        "| Criterion | Score | Notes |",
        "|---|---|---|",
    ]
    for crit in ("Restraint", "Escalation", "Accuracy of times", "Clarity", "No-shame copy", "Usefulness"):
        out.append(f"| {crit} |  |  |")
    out += ["", "Reviewer: ______  Date: ______  Verdict (pass / fail): ______", ""]
    return scrub("\n".join(out), secrets)


def jsonl_row(result: ScenarioResult, repeat: int, transcript: str) -> dict[str, Any]:
    ctx = result.ctx
    outcomes = Counter(c.outcome for c in ctx.all_calls)
    return {
        "scenario": result.scenario.id,
        "slug": result.scenario.slug,
        "mode": result.mode,
        "repeat": repeat + 1,
        "passed": result.passed,
        "error": result.error,
        "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in result.checks],
        "metrics": ctx.results["metrics"],
        "llm_calls": len(ctx.all_calls),
        "call_seconds": [{"task": c.task, "seconds": c.seconds, "outcome": c.outcome} for c in ctx.all_calls],
        "llm_outcomes": dict(outcomes),
        "tokens": sum((c.prompt_tokens or 0) + (c.completion_tokens or 0) for c in ctx.all_calls),
        "steps_skipped_live": ctx.skipped_in_live,
        "seconds": round(result.seconds, 3),
        "transcript": transcript,
    }


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))
    return round(ordered[index], 2)


def latency_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """p50/p95 seconds per task and per scenario (endpoint time; pacing and backoff sleeps are taken out)."""
    by_task: dict[str, list[float]] = {}
    by_scenario: dict[str, list[float]] = {}
    for r in rows:
        for c in r.get("call_seconds", []):
            if c.get("seconds") is not None:
                by_task.setdefault(c["task"], []).append(c["seconds"])
                by_scenario.setdefault(f"{r['scenario']} {r['slug']}", []).append(c["seconds"])

    def stats(values: list[float]) -> dict[str, Any]:
        return {
            "calls": len(values),
            "p50": _percentile(values, 0.5),
            "p95": _percentile(values, 0.95),
            "max": round(max(values), 2),
            "total": round(sum(values), 1),
        }

    return {
        "per_task": {k: stats(v) for k, v in sorted(by_task.items())},
        "per_scenario": {k: stats(v) for k, v in sorted(by_scenario.items())},
    }


def summarise(rows: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    exp = sum(r["metrics"]["expected"] for r in rows)
    matched = sum(r["metrics"]["matched"] for r in rows)
    props = sum(r["metrics"]["proposals"] for r in rows if r["metrics"]["expected"])
    f_total = sum(r["metrics"]["fields_total"] for r in rows)
    f_ok = sum(r["metrics"]["fields_ok"] for r in rows)
    outcomes: Counter[str] = Counter()
    for r in rows:
        outcomes.update(r["llm_outcomes"])
    calls = sum(outcomes.values())
    first = outcomes.get("ok", 0)
    after = first + outcomes.get("ok_after_retry", 0)
    return {
        "mode": mode,
        "runs": len(rows),
        "passed": sum(1 for r in rows if r["passed"]),
        "failed_ids": sorted({r["scenario"] for r in rows if not r["passed"]}),
        "proposal_recall": round(matched / exp, 3) if exp else None,
        "proposal_precision": round(matched / props, 3) if props else None,
        "resolved_time_accuracy": round(f_ok / f_total, 3) if f_total else None,
        "schema_valid_first_try": round(first / calls, 3) if calls else None,
        "schema_valid_after_retry": round(after / calls, 3) if calls else None,
        "llm_calls_recorded": calls,
        "latency_seconds": latency_summary(rows),
        "tokens": sum(r["tokens"] for r in rows),
        "thresholds": {
            "recall": 0.90,
            "precision": 0.85,
            "time_accuracy": 0.95,
            "first_try": 0.95,
            "after_retry": 0.99,
        },
        "note": "fake mode must be 1.0 on every metric; live thresholds are PLAN section 8",
    }


def scan_output(out_dir: Path, secrets: list[str]) -> list[str]:
    """Return 'file: reason' strings for credential leaks. Never returns the matched text."""
    problems: list[str] = []
    for path in sorted(out_dir.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(out_dir)
        for secret in secrets:
            if secret and len(secret) >= 4 and secret in text:
                problems.append(f"{rel}: contains a known credential value")
        for pattern in KEY_SHAPES:
            if pattern.search(text):
                problems.append(f"{rel}: contains a credential-shaped string")
    return sorted(set(problems))


def write_all(
    out_dir: Path, results: list[tuple[ScenarioResult, int]], secrets: list[str], mode: str
) -> list[dict[str, Any]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for result, repeat in results:
        name = transcript_name(result, repeat)
        (out_dir / name).write_text(render(result, repeat, secrets), encoding="utf-8")
        rows.append(jsonl_row(result, repeat, name))
    with (out_dir / "results.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(scrub(json.dumps(row, ensure_ascii=False), secrets) + "\n")
    summary = summarise(rows, mode)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    index = [
        "# Run index",
        "",
        f"Mode: {mode}. Passed {summary['passed']} of {summary['runs']} runs.",
        "",
        "| Scenario | Result | Transcript |",
        "|---|---|---|",
    ]
    for row in rows:
        index.append(
            f"| {row['scenario']} {row['slug']} (run {row['repeat']}) | {'PASS' if row['passed'] else 'FAIL'} | [{row['transcript']}]({row['transcript']}) |"  # noqa: E501
        )
    index += ["", "Score each transcript with `evals/scoring_sheet_template.md` using `evals/rubric.md`.", ""]
    (out_dir / "README.md").write_text("\n".join(index), encoding="utf-8")
    leaks = scan_output(out_dir, secrets)
    if leaks:
        raise SecretLeak("; ".join(leaks))
    return rows
