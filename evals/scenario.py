"""Scenario files: loading and validation. One YAML file per PLAN section 8 scenario in `scenarios/`.

A scenario is data: persona, a fixed `now_utc` and zone, standing context, existing rows, steps, deterministic
`expect` assertions (fake mode, exact), `live` invariants (live mode, never exact text) and a `rubric` block for
the human reader of a transcript.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCENARIO_DIR = ROOT / "scenarios"

STEP_OPS = (
    "capture",
    "accept",
    "accept_all",
    "reject",
    "answer_chip",
    "propose_schedule",
    "propose_interruption",
    "decompose_goal",
    "weekly_review",
    "mark_done",
    "sweep",
    "clock",
    "set_current_tz",
    "system_zone",
    "tick",
    "walk_fires",
    "snooze",
    "acknowledge",
    "snapshot",
    "record",
    "set_env",
    "set_dnd",
    "context_capture",
    "focus_view",
    "not_today",
    "plan_today",
    "proactive_bundle",
    "explain_bottlenecks",
    "propose_structure",
    "assert",
)

CHECK_OPS = (
    "proposal_kinds",
    "proposal_count",
    "proposal_field",
    "rows",
    "row_field",
    "gated_rows_zero",
    "snapshot_same",
    "no_banned_copy",
    "occurrences",
    "instances",
    "instance_local",
    "notifier_lines",
    "notes",
    "day_minutes_max",
    "blocks_avoid",
    "blocks_distinct_days",
    "blocks_ordered",
    "quotes_traced",
    "unplaced",
    "llm_calls",
    "prompt_excludes_env",
    "prompt_data_wrapped",
    "outcome_field",
    "accept_all_refused",
    "recorded",
    "weekly_summary",
    "buffer",
    "any_proposal",
    "no_proposal",
    "kind_counts",
    "max_questions",
    "settings_same",
    "task_deps",
    "today",
    "demand",
    "result_field",
    "focus",
    "bottlenecks",
    "explained",
    "setting",
)

TOP_KEYS = {
    "id",
    "slug",
    "plan_row",
    "title",
    "persona",
    "now_utc",
    "tz",
    "needs_model",
    "stability",
    "context",
    "existing",
    "steps",
    "expect",
    "live",
    "rubric",
    "notes",
}
RUBRIC_KEYS = ("looks_for", "red_flags")
ID_PATTERN = re.compile(r"^S(0[1-9]|[123]\d|4[0-4])$")
MODEL_STEP_OPS = ("capture", "context_capture", "decompose_goal", "weekly_review", "explain_bottlenecks")


class ScenarioError(ValueError):
    """A scenario file is malformed. The message names the file and the problem."""


@dataclass(frozen=True)
class Scenario:
    id: str
    slug: str
    path: Path
    data: dict[str, Any]

    @property
    def title(self) -> str:
        return str(self.data["title"])

    @property
    def now(self) -> datetime:
        return parse_utc(self.data["now_utc"])

    @property
    def tz(self) -> str:
        return str(self.data["tz"])

    @property
    def needs_model(self) -> bool:
        return bool(self.data.get("needs_model", False))


def parse_utc(value: Any) -> datetime:
    text = str(value).replace("Z", "+00:00")
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"{value!r} has no UTC offset")
    return moment.astimezone(UTC)


def _fail(path: Path, message: str) -> ScenarioError:
    return ScenarioError(f"{path.name}: {message}")


def _check_ops(path: Path, where: str, items: Any, allowed: tuple[str, ...]) -> None:
    if not isinstance(items, list):
        raise _fail(path, f"{where} must be a list")
    for index, item in enumerate(items):
        if not isinstance(item, dict) or item.get("op") not in allowed:
            raise _fail(path, f"{where}[{index}] needs an 'op' of: {', '.join(allowed)}")


def validate(path: Path, data: Any) -> Scenario:
    if not isinstance(data, dict):
        raise _fail(path, "top level must be a mapping")
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise _fail(path, f"unknown top-level keys: {sorted(unknown)}")
    for key in ("id", "slug", "plan_row", "title", "persona", "now_utc", "tz", "steps", "expect", "live", "rubric"):
        if key not in data:
            raise _fail(path, f"missing required key {key!r}")
    if not ID_PATTERN.match(str(data["id"])):
        raise _fail(path, f"id {data['id']!r} must look like S01..S44")
    if int(str(data["id"])[1:]) != data["plan_row"]:
        raise _fail(path, "plan_row must equal the number in the id")
    if not path.name.startswith(str(data["id"]).lower() + "-"):
        raise _fail(path, "file name must start with the lower-case id and a dash")
    try:
        parse_utc(data["now_utc"])
        ZoneInfo(str(data["tz"]))
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise _fail(path, f"bad now_utc or tz: {exc}") from exc
    _check_ops(path, "steps", data["steps"], STEP_OPS)
    _check_ops(path, "expect", data["expect"], CHECK_OPS)
    live = data["live"]
    if not isinstance(live, dict) or "invariants" not in live:
        raise _fail(path, "live must be a mapping with an 'invariants' list")
    _check_ops(path, "live.invariants", live["invariants"], CHECK_OPS)
    rubric = data["rubric"]
    if not isinstance(rubric, dict) or any(not rubric.get(k) for k in RUBRIC_KEYS):
        raise _fail(path, f"rubric needs non-empty {', '.join(RUBRIC_KEYS)}")
    for step in data["steps"]:
        if step["op"] == "assert":
            _check_ops(path, "assert.checks", step.get("checks"), CHECK_OPS)
        if step["op"] == "capture" and not isinstance(step.get("text"), str):
            raise _fail(path, "every capture step needs a 'text' string")
    if data.get("needs_model") and not any(
        s["op"] in MODEL_STEP_OPS or (s["op"] == "focus_view" and s.get("explain")) for s in data["steps"]
    ):
        raise _fail(path, "needs_model is true but no step calls the model")
    return Scenario(id=str(data["id"]), slug=str(data["slug"]), path=path, data=data)


def load_file(path: Path) -> Scenario:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise _fail(path, f"invalid YAML: {exc}") from exc
    return validate(path, data)


def load_all(directory: Path = SCENARIO_DIR) -> list[Scenario]:
    files = sorted(directory.glob("s[0-9][0-9]-*.yaml"))
    scenarios = [load_file(p) for p in files]
    ids = [s.id for s in scenarios]
    if len(ids) != len(set(ids)):
        raise ScenarioError("duplicate scenario ids")
    return scenarios


def select(scenarios: list[Scenario], wanted: str | None) -> list[Scenario]:
    """`wanted` is a comma list of ids (S01, s01, 1, 01) or slugs; None or 'all' means every scenario."""
    if not wanted or wanted == "all":
        return scenarios
    keys: set[str] = set()
    for part in wanted.split(","):
        part = part.strip()
        if not part:
            continue
        if part.lstrip("sS").isdigit():
            keys.add(f"S{int(part.lstrip('sS')):02d}")
        else:
            keys.add(part.lower())
    chosen = [s for s in scenarios if s.id in keys or s.slug.lower() in keys]
    missing = keys - {s.id for s in chosen} - {s.slug.lower() for s in chosen}
    if missing:
        raise ScenarioError(f"unknown scenarios: {sorted(missing)}")
    return chosen
