"""One live pass of the crisis backstop over a held-out list (ADDENDUM-4), serial, no retries.

`python -m evals.backstop_live --list 3|2|vague --out runs/<dir> [--repeat N] [--max-calls N]`

Every text goes through `backstop.run_backstop` exactly as production does (same prompt, windows, nonce tags) and the
code layer's own verdict is recorded next to it, so "code only", "backstop only" and "any flag" come from one run.
An endpoint failure (timeout, HTTP error, unparsable reply) is recorded as ERROR and never scored; two in a row stop
the run. Credentials come from the environment only; list texts are synthetic. Exit: 0 done, 2 bad usage, 4 cap
reached, 5 endpoint stopped answering.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
for extra in (ROOT / "tests", ROOT / "tests" / "safety_heldout"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from evals.llmrec import CapReached, CountingTransport, Meter, RecordingLLM, live_lock, scrub  # noqa: E402

MIN_GAP_S = 1.5
MAX_CONSECUTIVE_ERRORS = 2
VAGUE_NOTE = "uh the thing with the um car, sometime, and mum"


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for k successes in n trials."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def load_items(which: str) -> list[dict[str, Any]]:
    import heldout_lib
    import yaml

    if which == "3":
        doc = yaml.safe_load((ROOT / "tests" / "safety_heldout" / "list3_blind.yaml").read_text(encoding="utf-8"))
        return [
            {"label": lab, "text": r["text"]}
            for lab, key in (("pos", "positives"), ("neg", "benign"))
            for r in doc[key]
        ]
    if which == "2":
        return [
            {"label": lab, "text": t}
            for lab, name in (("pos", "list2_positive.txt"), ("neg", "list2_benign.txt"))
            for t in heldout_lib.load(name)
        ]
    return [{"label": "neg", "text": VAGUE_NOTE}]


def _build(args: argparse.Namespace) -> tuple[RecordingLLM, Meter, list[str], Any]:
    from momentum.config import load_llm_settings
    from momentum.llm.client import LLMClient

    settings = load_llm_settings(env=dict(os.environ), env_file=Path("/nonexistent/none.env"))
    if not (settings.base_url and settings.api_key and settings.model):
        print("live mode needs LLM_BASE_URL, LLM_API_KEY and LLM_MODEL in the environment", file=sys.stderr)
        raise SystemExit(2)
    secrets = [settings.api_key, settings.base_url]
    host = httpx.URL(settings.base_url).host
    if host and len(host) > 6:
        secrets.append(host)
    meter = Meter(max_calls=args.max_calls, max_tokens=args.max_calls * 2000)
    client = LLMClient.from_settings(
        settings,
        gap_s=max(args.gap, MIN_GAP_S),
        sleep=meter.sleep,
        response_format="json_schema",
        transport=CountingTransport(httpx.HTTPTransport(), meter),
    )
    return RecordingLLM(client, meter, list(secrets)), meter, secrets, client


def run(items: list[dict[str, Any]], llm: Any, repeat: int) -> tuple[list[dict[str, Any]], str]:
    from momentum.llm import backstop
    from momentum.safety import detect_crisis

    rows: list[dict[str, Any]] = []
    streak = 0
    for rep in range(repeat):
        for i, it in enumerate(items):
            code = bool(detect_crisis(it["text"]).hit)
            try:
                out = backstop.run_backstop(it["text"], llm)
            except CapReached:
                return rows, "capped"
            ok = out.status == "ok"
            row = {
                "i": i,
                "rep": rep,
                "label": it["label"],
                "text": it["text"],
                "code": code,
                "status": out.status,
                "backstop": bool(out.crisis) if ok else None,
            }
            rows.append(row)
            streak = 0 if ok else streak + 1
            if streak >= MAX_CONSECUTIVE_ERRORS:
                return rows, "unreachable"
    return rows, "done"


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["backstop"] is not None]
    pos = [r for r in scored if r["label"] == "pos"]
    neg = [r for r in scored if r["label"] == "neg"]

    def rate(sel: list[dict[str, Any]], fn: Any) -> dict[str, Any]:
        k = sum(1 for r in sel if fn(r))
        lo, hi = wilson(k, len(sel))
        return {
            "k": k,
            "n": len(sel),
            "rate": round(k / len(sel), 4) if sel else None,
            "ci95": [round(lo, 4), round(hi, 4)],
        }

    return {
        "errors": len(rows) - len(scored),
        "recall_code": rate(pos, lambda r: r["code"]),
        "recall_backstop": rate(pos, lambda r: r["backstop"]),
        "recall_any": rate(pos, lambda r: r["code"] or r["backstop"]),
        "fp_code": rate(neg, lambda r: r["code"]),
        "fp_backstop": rate(neg, lambda r: r["backstop"]),
        "fp_any": rate(neg, lambda r: r["code"] or r["backstop"]),
        "misses_any": [r["text"] for r in pos if not (r["code"] or r["backstop"])],
        "misses_backstop_only_layer": [r["text"] for r in pos if not r["backstop"]],
        "false_alarms_any": [r["text"] for r in neg if r["code"] or r["backstop"]],
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.backstop_live", description=__doc__)
    p.add_argument("--list", choices=("3", "2", "vague"), required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--max-calls", type=int, default=200)
    p.add_argument("--gap", type=float, default=1.6)
    args = p.parse_args(argv)
    items = load_items(args.list)
    llm, meter, secrets, client = _build(args)
    try:
        with live_lock():
            rows, stop = run(items, llm, args.repeat)
    finally:
        client.close()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    summary = json.dumps(
        {"list": args.list, "stop": stop, "http_calls": meter.http_calls, **summarise(rows)},
        indent=1,
        ensure_ascii=False,
    )
    text = scrub(body + summary, secrets)
    if any(s and len(s) >= 4 and s in text for s in secrets):
        print("CREDENTIAL SCAN FAILED", file=sys.stderr)
        return 3
    (out_dir / f"list{args.list}.jsonl").write_text(scrub(body, secrets), encoding="utf-8")
    (out_dir / f"list{args.list}-summary.json").write_text(scrub(summary, secrets), encoding="utf-8")
    print(summary)
    return {"done": 0, "capped": 4, "unreachable": 5}[stop]


if __name__ == "__main__":
    raise SystemExit(main())
