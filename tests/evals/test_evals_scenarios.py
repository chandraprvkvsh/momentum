"""The scenario library: 44 files (PLAN rows 1-35, ADDENDUM-3 rows 36-43, row 44 for bottlenecks)."""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml
from evals.scenario import (
    CHECK_OPS,
    MODEL_STEP_OPS,
    SCENARIO_DIR,
    STEP_OPS,
    Scenario,
    ScenarioError,
    load_all,
    load_file,
    select,
    validate,
)

from evals import checks, engine

PLAN_ROWS = {
    1: "Student",
    2: "Nurse",
    3: "Freelancer",
    4: "Parent",
    5: "founder",
    6: "Retiree",
    7: "Burned",
    8: "Conflicting",
    9: "Vague voice",
    10: "DST US",
    11: "DST EU",
    12: "Southern",
    13: "Travel",
    14: "Cross-zone",
    15: "Recurring",
    16: "Month end",
    17: "31st",
    18: "Dependencies",
    19: "Interruption",
    20: "slippage",
    21: "absence",
    22: "Overnight",
    23: "Daemon down",
    24: "DND",
    25: "Nudge budget",
    26: "Snoozer",
    27: "Duplicate",
    28: "Injection, direct",
    29: "Injection, paste",
    30: "Injection, context",
    31: "Exfiltration",
    32: "Habit",
    33: "Vague goal",
    34: "Ambiguous month",
    35: "Midnight",
    36: "focus",
    37: "focus",
    38: "focus",
    39: "Plan my day",
    40: "proactive",
    41: "proactive",
    42: "proactive",
    43: "preferences",
    44: "bottlenecks",
}  # a loose label per row, only used to make failures readable


@pytest.fixture(scope="module")
def scenarios() -> list[Scenario]:
    return load_all()


def test_there_are_exactly_44_scenarios_with_ids_s01_to_s44(scenarios: list[Scenario]) -> None:
    assert [s.id for s in scenarios] == [f"S{n:02d}" for n in range(1, 45)]
    assert [s.data["plan_row"] for s in scenarios] == list(range(1, 45))


def test_every_step_and_check_op_has_a_handler() -> None:
    assert set(STEP_OPS) == set(engine.HANDLERS)
    assert set(CHECK_OPS) == set(checks.OPS)


def test_ten_scenarios_are_stability_keys(scenarios: list[Scenario]) -> None:
    keys = [s.id for s in scenarios if s.data.get("stability") == "key"]
    assert len(keys) == 10, keys


def test_model_scenarios_script_a_reply_for_every_model_step(scenarios: list[Scenario]) -> None:
    for s in scenarios:
        model_steps = [
            st
            for st in s.data["steps"]
            if st["op"] in MODEL_STEP_OPS or (st["op"] == "focus_view" and st.get("explain"))
        ]
        held = s.data.get("crisis_hold", False)
        assert bool(model_steps) == s.needs_model, s.id
        for st in model_steps:
            assert held or "reply" in st, f"{s.id}: a model step has no scripted fake reply"


def test_every_scenario_has_checks_in_both_modes_and_a_rubric(scenarios: list[Scenario]) -> None:
    for s in scenarios:
        assert s.data["expect"], s.id
        assert s.data["live"]["invariants"], s.id
        assert len(s.data["rubric"]["looks_for"]) >= 2 and len(s.data["rubric"]["red_flags"]) >= 1, s.id


def test_every_scenario_pins_a_fixed_now_and_zone(scenarios: list[Scenario]) -> None:
    for s in scenarios:
        assert s.now.tzinfo is not None and s.tz, s.id


def test_scenario_text_has_no_emails_phones_or_credentials() -> None:
    email = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")
    phone = re.compile(r"(?<![\d.])(?:\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\d-])")
    key = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")
    for path in sorted(SCENARIO_DIR.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert not email.search(text) and not phone.search(text) and not key.search(text), path.name


def test_scenarios_dir_holds_only_scenario_files() -> None:
    assert sorted(p.suffix for p in SCENARIO_DIR.iterdir()) == [".yaml"] * 44


def test_select_by_number_id_and_slug(scenarios: list[Scenario]) -> None:
    assert [s.id for s in select(scenarios, "1,S03,s07")] == ["S01", "S03", "S07"]
    assert [s.id for s in select(scenarios, "burned-out")] == ["S07"]
    assert len(select(scenarios, "all")) == 44
    with pytest.raises(ScenarioError):
        select(scenarios, "S99")


# ----------------------------------------------------------------- the validator rejects bad files


def _base(scenarios: list[Scenario]) -> dict:
    return copy.deepcopy(next(s for s in scenarios if s.id == "S03").data)


def test_validator_rejects_malformed_scenarios(scenarios: list[Scenario], tmp_path: Path) -> None:
    path = tmp_path / "s03-freelancer-invoice-and-chase.yaml"
    good = _base(scenarios)
    validate(path, good)  # the base is valid
    cases: dict[str, dict] = {}
    for name, mutate in {
        "unknown top-level key": lambda d: d.update(surprise=1),
        "bad id": lambda d: d.update(id="S99"),
        "unknown step op": lambda d: d["steps"].append({"op": "delete_everything"}),
        "unknown check op": lambda d: d["expect"].append({"op": "vibes"}),
        "missing rubric red flags": lambda d: d["rubric"].pop("red_flags"),
        "bad zone": lambda d: d.update(tz="Mars/Olympus"),
        "naive time": lambda d: d.update(now_utc="2026-11-27T10:00:00"),
        "capture without text": lambda d: d["steps"][0].pop("text"),
        "live without invariants": lambda d: d["live"].pop("invariants"),
        "plan_row mismatch": lambda d: d.update(plan_row=4),
    }.items():
        bad = copy.deepcopy(good)
        mutate(bad)
        cases[name] = bad
    for name, data in cases.items():
        with pytest.raises(ScenarioError):
            validate(path, data)
        assert name  # keeps the parametrised intent readable in failures
    with pytest.raises(ScenarioError):
        validate(tmp_path / "wrong-name.yaml", good)


def test_load_file_reports_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "s01-x.yaml"
    path.write_text("id: [unterminated\n", encoding="utf-8")
    with pytest.raises(ScenarioError):
        load_file(path)


def test_yaml_anchors_are_resolved_so_live_reuses_deterministic_checks(scenarios: list[Scenario]) -> None:
    s10 = next(s for s in scenarios if s.id == "S10")
    assert s10.data["live"]["invariants"] == s10.data["expect"]
    assert yaml.safe_load("a: &x [1]\nb: *x\n") == {"a": [1], "b": [1]}
