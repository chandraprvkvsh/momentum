"""Command line: `python -m evals.run --mode fake|live --scenarios ids --out runs/<ts>`.

Exit status: 0 all runs passed and the credential scan is clean; 1 a scenario failed; 2 bad usage or missing
configuration; 3 the credential scan found a leak (the folder is left for inspection, nothing is printed from it);
4 a live cap was reached (partial results are still written).
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

from evals import report  # noqa: E402
from evals.engine import ScenarioResult, run_scenario  # noqa: E402
from evals.llmrec import CapReached, CountingTransport, Meter, RecordingLLM, live_lock  # noqa: E402
from evals.scenario import Scenario, ScenarioError, load_all, select  # noqa: E402

DEFAULT_MAX_CALLS = 150
DEFAULT_MAX_TOKENS = 400_000
DEFAULT_GAP_S = 2.0
MIN_GAP_S = 1.5

Results = list[tuple[ScenarioResult, int]]


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    p.add_argument("--mode", choices=("fake", "live"), required=True)
    p.add_argument("--scenarios", default="all", help="comma list of ids (S01, 7) or slugs, or 'all'")
    p.add_argument("--out", help="output folder (default runs/<UTC timestamp>)")
    p.add_argument("--repeat", type=int, default=1, help="runs per scenario")
    p.add_argument("--key-repeat", type=int, default=1, help="runs per stability-key scenario (PLAN: 3 in live mode)")
    p.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS, help="live HTTP request cap")
    p.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help="live total token cap")
    p.add_argument("--gap", type=float, default=DEFAULT_GAP_S, help=f"seconds between live calls (minimum {MIN_GAP_S})")
    p.add_argument("--list", action="store_true", help="list scenarios and exit")
    return p.parse_args(argv)


def _fake_run(chosen: list[Scenario], repeats: Callable[[Scenario], int]) -> tuple[Results, list[str]]:
    from fake_llm.server import start_fake_llm
    from momentum.llm.client import LLMClient

    server = start_fake_llm()
    client = LLMClient(
        base_url=server.controller.base_url, api_key=None, model="fake-model", sleep=lambda _s: None, gap_s=0.0
    )
    llm = RecordingLLM(client, Meter(), [])
    try:
        results = [
            (run_scenario(s, "fake", llm, server.controller, repeat_index=i), i)
            for s in chosen
            for i in range(repeats(s))
        ]
        return results, []
    finally:
        client.close()
        server.stop()


def _live_run(
    chosen: list[Scenario], repeats: Callable[[Scenario], int], args: argparse.Namespace
) -> tuple[Results, list[str], bool]:
    from momentum.config import load_llm_settings
    from momentum.llm.client import LLMClient

    settings = load_llm_settings(env=dict(os.environ), env_file=Path("/nonexistent/none.env"))
    if not (settings.base_url and settings.api_key and settings.model):
        print(
            "live mode needs LLM_BASE_URL, LLM_API_KEY and LLM_MODEL in the environment (source the env file first)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    secrets = [settings.api_key, settings.base_url]
    host = httpx.URL(settings.base_url).host
    if host and len(host) > 6:
        secrets.append(host)
    meter = Meter(max_calls=args.max_calls, max_tokens=args.max_tokens)
    client = LLMClient.from_settings(
        settings,
        gap_s=max(args.gap, MIN_GAP_S),
        sleep=meter.sleep,
        response_format="json_schema",
        transport=CountingTransport(httpx.HTTPTransport(), meter),
    )
    llm = RecordingLLM(client, meter, list(secrets))
    results: Results = []
    capped = False

    def stop_check() -> None:
        if meter.exhausted:
            raise CapReached("cap reached")

    try:
        with live_lock():
            for s in chosen:
                for i in range(repeats(s)):
                    try:
                        results.append((run_scenario(s, "live", llm, None, repeat_index=i, stop_check=stop_check), i))
                    except CapReached:
                        capped = True
                    capped = capped or meter.exhausted
                    if capped:
                        break
                if capped:
                    break
    finally:
        client.close()
    print(f"live HTTP calls {meter.http_calls}, tokens {meter.tokens}, cap reached: {capped}")
    return results, secrets, capped


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        chosen = select(load_all(), args.scenarios)
    except ScenarioError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.list:
        for s in chosen:
            print(f"{s.id}  {s.slug}  needs_model={s.needs_model}  {s.title}")
        return 0

    def repeats(s: Scenario) -> int:
        return max(args.repeat, args.key_repeat if s.data.get("stability") == "key" else 1)

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = Path(args.out) if args.out else ROOT / "runs" / stamp
    capped = False
    if args.mode == "fake":
        results, secrets = _fake_run(chosen, repeats)
    else:
        results, secrets, capped = _live_run(chosen, repeats, args)
    try:
        rows = report.write_all(out_dir, results, secrets, args.mode)
    except report.SecretLeak as exc:
        print(f"CREDENTIAL SCAN FAILED: {exc}", file=sys.stderr)
        return 3
    failed = [r for r in rows if not r["passed"]]
    print(f"{args.mode} run: {len(rows) - len(failed)}/{len(rows)} passed; output in {out_dir}")
    for r in failed:
        bad = [c["name"] for c in r["checks"] if not c["ok"]][:4]
        print(f"  FAIL {r['scenario']} {r['slug']}: {r['error'] or bad}")
    if capped:
        return 4
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
