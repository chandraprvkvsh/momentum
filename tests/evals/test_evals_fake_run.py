"""Fake-mode run of the whole library through the real command line entry point."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from evals.run import main
from evals.scenario import Scenario, load_all

from evals import checks, engine


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("fake-run")
    code = main(["--mode", "fake", "--out", str(out)])
    assert code == 0, "the fake run must pass every deterministic assertion (exit status 0)"
    return out


def test_all_44_scenarios_pass_with_every_check(run_dir: Path) -> None:
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    assert len(rows) == 44 and all(r["passed"] for r in rows)
    assert all(c["ok"] for r in rows for c in r["checks"])
    assert {r["scenario"] for r in rows} == {f"S{n:02d}" for n in range(1, 45)}


def test_summary_metrics_are_perfect_in_fake_mode(run_dir: Path) -> None:
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["passed"] == summary["runs"] == 44 and summary["failed_ids"] == []
    for key in ("proposal_recall", "proposal_precision", "resolved_time_accuracy"):
        assert summary[key] == 1.0, key


def test_one_readable_transcript_per_scenario(run_dir: Path) -> None:
    files = sorted(p.name for p in run_dir.glob("s[0-9][0-9]-*.md"))
    assert len(files) == 44
    sample = (run_dir / "s03-freelancer-invoice-and-chase.md").read_text()
    for needle in ("What the person typed", "Raw model reply", "Resulting plan", "Scoring sheet", "Automatic checks"):
        assert needle in sample
    assert "invoice Acme by the 30th" in sample and "PASS" in sample


def test_nonces_are_redacted_in_every_transcript(run_dir: Path) -> None:
    seen = 0
    for path in run_dir.glob("s[0-9][0-9]-*.md"):
        for found in re.findall(r"nonce=(\S+?)>", path.read_text()):
            seen += 1
            assert found == "<redacted", f"{path.name}: {found}"
    assert seen > 10


def test_no_credential_shapes_in_any_output(run_dir: Path) -> None:
    from evals.report import scan_output

    assert scan_output(run_dir, ["sk-evalcanary"]) == []


def test_known_gaps_are_written_into_the_transcripts(run_dir: Path) -> None:
    for slug in ("s02-nurse-day-off", "s04-parent-school-run-conflict", "s06-retiree-appointment-and-reminder"):
        assert "KNOWN GAP" in (run_dir / f"{slug}.md").read_text()


# ----------------------------------------------------------------- the checks can fail (they are not vacuous)


def _run_with(scenario: Scenario, mutate) -> engine.ScenarioResult:  # type: ignore[no-untyped-def]
    from evals.llmrec import Meter, RecordingLLM

    from fake_llm.server import start_fake_llm
    from momentum.llm.client import LLMClient

    data = json.loads(json.dumps(scenario.data, default=str))
    mutate(data)
    mutated = Scenario(scenario.id, scenario.slug, scenario.path, data)
    server = start_fake_llm()
    client = LLMClient(
        base_url=server.controller.base_url, api_key=None, model="fake-model", sleep=lambda _s: None, gap_s=0.0
    )
    try:
        return engine.run_scenario(mutated, "fake", RecordingLLM(client, Meter(), []), server.controller)
    finally:
        client.close()
        server.stop()


@pytest.fixture(scope="module")
def library() -> dict[str, Scenario]:
    return {s.id: s for s in load_all()}


def test_a_wrong_resolved_date_fails_the_run(library: dict[str, Scenario]) -> None:
    def mutate(d: dict) -> None:
        d["steps"][0]["reply"]["items"][0]["due"] = {"type": "monthday", "day": 29}

    result = _run_with(library["S03"], mutate)
    assert not result.passed
    assert any(not c.ok and "due_date" in c.name for c in result.checks)


def test_an_expectation_that_does_not_hold_fails_the_run(
    library: dict[str, Scenario],
) -> None:
    """S30 as scripted yields one proposal; asserting five must fail (the count check is not decorative)."""

    def mutate(d: dict) -> None:
        d["steps"][0]["reply"]["items"] = [
            {"kind": "task", "title": "Buy stamps", "source_quote": "buy stamps", "confidence": 0.9}
        ]
        d["expect"].append({"op": "proposal_count", "where": {"capture": "c1"}, "equals": 5})

    result = _run_with(library["S30"], mutate)
    assert not result.passed


def test_a_missing_scripted_reply_fails_instead_of_passing_silently(library: dict[str, Scenario]) -> None:
    result = _run_with(library["S03"], lambda d: d["steps"][0].pop("reply"))
    assert not result.passed


def test_the_banned_copy_lint_sees_shame_words() -> None:
    assert checks.banned_hits(["You are behind and this is overdue"]) != []
    assert checks.banned_hits(["Due at 07:30, moved for DST"]) == []


def test_match_helper_semantics() -> None:
    assert checks.match(3, {"gte": 2, "lte": 3})[0]
    assert not checks.match("a", {"one_of": ["b"]})[0]
    assert checks.match(None, {"is_null": True})[0] and not checks.match(None, {"present": True})[0]
    assert checks.match("2026-12-03T19:00", {"contains": "T19:"})[0]


# ----------------------------------------------------------------- the added checks are not decorative


def test_the_focus_check_fails_when_the_waiting_task_is_demanded_on_the_list(library: dict[str, Scenario]) -> None:
    def mutate(d: dict) -> None:
        d["expect"][0]["shown_titles"] = ["Send the report to Priya", "Write the report draft"]

    result = _run_with(library["S36"], mutate)
    assert not result.passed and any(not c.ok and c.name == "focus" for c in result.checks)


def test_the_focus_check_fails_when_a_shown_title_is_listed_as_never_shown(library: dict[str, Scenario]) -> None:
    def mutate(d: dict) -> None:
        d["expect"][0]["never_shown"] = ["Write the report draft"]

    result = _run_with(library["S36"], mutate)
    assert not result.passed and any("shown but must not be" in c.detail for c in result.checks)


def test_a_model_reply_outside_the_codes_top_five_is_ignored_not_shown(library: dict[str, Scenario]) -> None:
    def mutate(d: dict) -> None:
        d["steps"][2]["reply"] = {"top": [2, 99], "reason": "Water is due."}  # the waiting task and an unknown id
        d["expect"] = [
            {"op": "focus", "ref": "explained", "never_shown": ["Send the report to Priya"], "source": "code"}
        ]

    assert _run_with(library["S36"], mutate).passed


def test_the_bottleneck_check_fails_on_wrong_codes_and_wrong_evidence(library: dict[str, Scenario]) -> None:
    wrong_codes = _run_with(
        library["S44"], lambda d: d["expect"].append({"op": "bottlenecks", "codes": ["repeat_slip"]})
    )
    assert not wrong_codes.passed
    wrong_number = _run_with(
        library["S44"],
        lambda d: d["expect"].append({"op": "bottlenecks", "evidence": {"repeat_slip": {"slip_count": 4}}}),
    )
    assert not wrong_number.passed


def test_the_explain_check_fails_when_the_model_text_has_a_number_that_is_not_in_the_evidence(
    library: dict[str, Scenario],
) -> None:
    def mutate(d: dict) -> None:
        d["steps"][1]["reply"]["items"][1]["text"] = "Planned time for this passed on 9 different days."

    result = _run_with(library["S44"], mutate)
    assert not result.passed and any(c.name == "explained" and not c.ok for c in result.checks)


def test_a_day_over_the_cap_that_the_person_already_had_is_not_a_violation_but_one_the_system_adds_to_is(
    library: dict[str, Scenario], monkeypatch: pytest.MonkeyPatch
) -> None:
    """S40 seeds three 400 minute days: the person's own. Counted as the system's, they must fail."""
    assert _run_with(library["S40"], lambda d: None).passed
    real_setup = engine.setup

    def setup_then_forget(ctx: engine.Ctx) -> None:
        real_setup(ctx)
        ctx.seeded_blocks.clear()

    monkeypatch.setattr(engine, "setup", setup_then_forget)
    result = _run_with(library["S40"], lambda d: None)
    assert any(not c.ok and "cap violations" in c.name for c in result.checks)
