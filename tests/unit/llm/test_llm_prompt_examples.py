"""The few-shot examples in prompts/*.md must pass the code-side validators for their own input.

This ties the frozen prompts to the validators: if an example were rejected, either the prompt teaches the model
something the code refuses, or the validator is stricter than the contract.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from momentum.llm import validate
from momentum.llm.schemas import (
    ContextIntake,
    DecomposeGoal,
    ParseCapture,
    RankToday,
    ReplanOptions,
    VoiceCleanup,
    WeeklyReview,
)

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = re.compile(r"### Example \d+\nInput:\n(.*?)\nOutput: (\{[^\n]*\})$", re.S | re.M)
DATA = re.compile(r"<data nonce=EXAMPLE>\n(.*?)\n</data nonce=EXAMPLE>", re.S)


def examples(task: str) -> list[tuple[str, dict[str, Any]]]:
    text = (ROOT / "prompts" / f"{task}.md").read_text(encoding="utf-8")
    out = []
    for match in EXAMPLE.finditer(text):
        data = DATA.search(match.group(1))
        assert data, task
        out.append((data.group(1), json.loads(match.group(2))))
    assert len(out) >= 4, (task, len(out))
    return out


BAD_NOTES = {
    "when_untraced",
    "time_token_missing",
    "date_tokens_missing",
    "spec_untraced",
    "title_replaced",
    "downgraded_to_note",
    "dependency_dropped",
    "estimate_cleared",
    "energy_signal_stripped",
    "rolled_to_tomorrow",
    "date_year_corrected",
}


def test_parse_capture_examples_pass_the_validators() -> None:
    now = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    for data, output in examples("parse_capture"):
        note = data.split("note:\n", 1)[1]
        parsed = ParseCapture.model_validate(output)
        res = validate.validate_parse_capture(parsed, note)
        validate.finalise_times(res, now_utc=now, tz="Europe/London")
        assert res.drops == [], (note, res.drops)
        assert len(res.items) == len(parsed.items)
        bad = [n.code for n in res.notes if n.code in BAD_NOTES or n.code.startswith("lint_replaced")]
        assert bad == [], (note, bad)
        assert validate.parse_capture_check(parsed, note) == []


def test_context_intake_examples_pass_the_validators() -> None:
    for data, output in examples("context_intake"):
        new_text = data.split("new text:\n", 1)[1]
        parsed = ContextIntake.model_validate(output)
        res = validate.validate_context_intake(parsed, new_text=new_text, raw_reply=json.dumps(output))
        assert res.drops == [], (new_text, res.drops)
        assert len(res.updates) == len(parsed.updates)
        assert res.skipped_private is bool(parsed.skipped_private)
        assert res.raw_starts_with_brace


def test_decompose_examples_pass_the_validators() -> None:
    text = (ROOT / "prompts" / "decompose_goal.md").read_text(encoding="utf-8")
    for (data, output), match in zip(
        examples("decompose_goal"), re.finditer(r"capacity_minutes: (\d+)", text.split("## Examples")[1]), strict=True
    ):
        goal = re.search(r"^goal: (.*)$", data, re.M)
        assert goal
        parsed = DecomposeGoal.model_validate(output)
        if parsed.safety:
            continue
        res = validate.validate_decompose(
            parsed, goal_text=goal.group(1), target_date=None, capacity_minutes=int(match.group(1))
        )
        assert res.ok, (goal.group(1), res.retry_errors)
        assert res.drops == [] and res.retry_errors == [], (goal.group(1), res.drops, res.retry_errors)
        assert len(res.projects) == len(parsed.projects)
        assert res.needs_more == parsed.needs_more


def test_rank_today_examples_pass_the_validators() -> None:
    for data, output in examples("rank_today"):
        ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): ", data, re.M)]
        parsed = RankToday.model_validate(output)
        res = validate.validate_rank_today(parsed, input_ids=ids, input_text=data)
        assert res.top == parsed.top and res.reason == parsed.reason and res.drops == [] and not res.used_fallback


def test_weekly_review_examples_pass_the_validators() -> None:
    for data, output in examples("weekly_review"):
        facts = json.loads(data)
        parsed = WeeklyReview.model_validate(output)
        if parsed.safety:
            continue
        res = validate.validate_weekly_review(parsed, facts)
        assert not res.summary_replaced and res.summary == parsed.summary, (data, res.summary)
        assert res.drops == [] and len(res.suggestions) == len(parsed.suggestions)
        assert [s.kind for s in res.suggestions] == [s.kind for s in parsed.suggestions]
        assert [s.why for s in res.suggestions] == [s.why for s in parsed.suggestions]


def parse_replan_inputs(data: str) -> list[validate.ReplanInput]:
    items = []
    for m in re.finditer(r'^(\d+): (.*) \(slips (\d+), est (\d+)(?:, min "(.*?)")?(, unwanted: yes)?\)$', data, re.M):
        items.append(
            validate.ReplanInput(
                int(m.group(1)), m.group(2), int(m.group(3)), int(m.group(4)), m.group(5), bool(m.group(6))
            )
        )
    return items


def test_replan_examples_pass_the_validators() -> None:
    for data, output in examples("replan_options"):
        inputs = parse_replan_inputs(data)
        parsed = ReplanOptions.model_validate(output)
        assert validate.replan_check(parsed, inputs) == [], data
        if parsed.safety:
            continue
        res = validate.validate_replan_options(parsed, inputs, input_text=data)
        assert res.drops == [] and res.missing_ids == [], (data, res.drops)
        assert [o.option for o in res.options] == [o.option for o in parsed.options]
        assert [o.why for o in res.options] == [o.why for o in parsed.options]
        assert [o.mvv for o in res.options] == [o.mvv for o in parsed.options]


def test_voice_cleanup_examples_pass_the_validators() -> None:
    for raw, output in examples("voice_cleanup"):
        parsed = VoiceCleanup.model_validate(output)
        if parsed.safety:
            continue
        res = validate.validate_voice_cleanup(raw, parsed)
        assert not res.used_raw, (raw, res.reasons)


@pytest.mark.parametrize(
    "task",
    [
        "parse_capture",
        "context_intake",
        "decompose_goal",
        "rank_today",
        "weekly_review",
        "replan_options",
        "voice_cleanup",
    ],
)
def test_examples_exist(task: str) -> None:
    assert examples(task)
