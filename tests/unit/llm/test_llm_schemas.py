"""Pydantic schemas for T1, T3, T5-T9: every WhenSpec/RecurSpec form, hybrids rejected, caps, extras."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from momentum.interfaces import WhenSpec as DomainWhen
from momentum.llm import schemas
from momentum.llm.schemas import (
    TASK_MODELS,
    ContextIntake,
    DecomposeGoal,
    ParseCapture,
    RankToday,
    RecurSpec,
    ReplanOptions,
    VoiceCleanup,
    WeeklyReview,
    WhenSpec,
)

ROOT = Path(__file__).resolve().parents[3]
WHEN = TypeAdapter(WhenSpec)
RECUR = TypeAdapter(RecurSpec)

VALID_WHENS: list[dict[str, Any]] = [
    {"type": "relative_day", "days": 0},
    {"type": "relative_day", "days": 1, "time": "09:30"},
    {"type": "relative_day", "days": 0, "time": "23:00", "part_of_day": "tonight"},
    {"type": "relative_day", "days": 1, "part_of_day": "morning"},
    {"type": "weekday", "weekday": "tuesday", "which": "this", "time": "08:00"},
    {"type": "weekday", "weekday": "friday", "which": "next", "part_of_day": "afternoon"},
    {"type": "weekday", "weekday": "monday", "which": "this"},
    {"type": "monthday", "day": 30},
    {"type": "monthday", "day": 14, "time": "10:40"},
    {"type": "offset", "days": 0, "hours": 2, "minutes": 0},
    {"type": "offset", "days": 1, "hours": 0, "minutes": 0, "time": "07:15"},
    {"type": "month", "month": 3, "edge": "end"},
    {"type": "month", "month": 12, "edge": "unclear", "year": 2027},
    {"type": "date", "date": "2027-02-20"},
    {"type": "date", "date": "2026-12-09", "time": "10:00"},
    {"type": "date", "date": "2026-12-09", "part_of_day": "evening"},
    {"type": "weekday", "weekday": "friday", "which": "this", "time": "10:00", "tz": "America/New_York"},
    {"type": "monthday", "day": 1, "tz": "Europe/Berlin"},
]

INVALID_WHENS: list[tuple[str, dict[str, Any]]] = [
    ("hybrid monthday+month", {"type": "monthday", "day": 31, "month": 12}),
    ("hybrid offset+month", {"type": "offset", "days": 0, "hours": 0, "minutes": 0, "month": "december"}),
    ("hybrid date+weekday", {"type": "date", "date": "2026-12-09", "weekday": "friday"}),
    ("hybrid weekday+day", {"type": "weekday", "weekday": "friday", "which": "this", "day": 3}),
    ("hybrid relative_day+date", {"type": "relative_day", "days": 1, "date": "2026-12-01"}),
    ("unknown key", {"type": "relative_day", "days": 0, "bogus": 1}),
    ("unknown type", {"type": "fortnight", "days": 14}),
    ("missing type", {"days": 1}),
    ("bad time", {"type": "relative_day", "days": 0, "time": "9am"}),
    ("time out of range", {"type": "relative_day", "days": 0, "time": "24:30"}),
    ("day 0", {"type": "monthday", "day": 0}),
    ("day 32", {"type": "monthday", "day": 32}),
    ("negative days", {"type": "relative_day", "days": -1}),
    ("bad weekday", {"type": "weekday", "weekday": "funday", "which": "this"}),
    ("bad which", {"type": "weekday", "weekday": "friday", "which": "last"}),
    ("month 13", {"type": "month", "month": 13, "edge": "end"}),
    ("month as name", {"type": "month", "month": "december", "edge": "end"}),
    ("impossible date", {"type": "date", "date": "2026-13-40"}),
    ("date missing", {"type": "date"}),
    ("bad zone", {"type": "relative_day", "days": 0, "tz": "Mars/Olympus"}),
    ("tonight on weekday", {"type": "weekday", "weekday": "friday", "which": "this", "part_of_day": "tonight"}),
    ("negative offset", {"type": "offset", "days": 0, "hours": -2, "minutes": 0}),
]

VALID_RECURS: list[dict[str, Any]] = [
    {"freq": "daily", "interval": 1, "byweekday": [], "time": "07:00"},
    {"freq": "daily", "interval": 1, "time": "07:00"},
    {"freq": "weekly", "interval": 2, "byweekday": ["TU"], "time": "19:00"},
    {"freq": "weekly", "interval": 1, "byweekday": ["MO", "WE", "FR"], "part_of_day": "morning"},
    {"freq": "monthly", "interval": 1, "byweekday": [], "bymonthday": -1, "time": "09:00"},
    {"freq": "monthly", "interval": 1, "bymonthday": 31},
    {"freq": "monthly", "interval": 1, "bymonthday": 14, "until": "2027-06-30"},
    {"freq": "daily", "interval": 1, "count": 10},
    {"freq": "weekly", "interval": 1, "byweekday": ["FR"], "time": "10:00", "tz": "America/New_York"},
]

INVALID_RECURS: list[tuple[str, dict[str, Any]]] = [
    ("bymonthday 0", {"freq": "monthly", "interval": 1, "bymonthday": 0}),
    ("bymonthday -5", {"freq": "monthly", "interval": 1, "bymonthday": -5}),
    ("bymonthday 32", {"freq": "monthly", "interval": 1, "bymonthday": 32}),
    ("freq yearly", {"freq": "yearly", "interval": 1}),
    ("lowercase weekday", {"freq": "weekly", "interval": 1, "byweekday": ["mon"]}),
    ("interval 0", {"freq": "daily", "interval": 0}),
    ("extra key", {"freq": "daily", "interval": 1, "when": "now"}),
    ("bad until", {"freq": "daily", "interval": 1, "until": "tomorrow"}),
    ("count 0", {"freq": "daily", "interval": 1, "count": 0}),
    ("bad time", {"freq": "daily", "interval": 1, "time": "7"}),
    ("bad tz", {"freq": "daily", "interval": 1, "tz": "Nowhere/Land"}),
]


@pytest.mark.parametrize("spec", VALID_WHENS, ids=lambda s: json.dumps(s, sort_keys=True)[:70])
def test_every_whenspec_form_is_accepted(spec: dict[str, Any]) -> None:
    parsed = WHEN.validate_python(spec)
    dumped = parsed.model_dump(exclude_none=True)
    assert dumped["type"] == spec["type"]


@pytest.mark.parametrize(("name", "spec"), INVALID_WHENS, ids=[n for n, _ in INVALID_WHENS])
def test_hybrids_and_bad_whenspecs_are_rejected(name: str, spec: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        WHEN.validate_python(spec)


@pytest.mark.parametrize("spec", VALID_RECURS, ids=lambda s: json.dumps(s, sort_keys=True)[:70])
def test_every_recurspec_form_is_accepted(spec: dict[str, Any]) -> None:
    assert RECUR.validate_python(spec).freq == spec["freq"]


@pytest.mark.parametrize(("name", "spec"), INVALID_RECURS, ids=[n for n, _ in INVALID_RECURS])
def test_bad_recurspecs_are_rejected(name: str, spec: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RECUR.validate_python(spec)


def test_domain_conversion_whenspec() -> None:
    spec = WHEN.validate_python(
        {"type": "weekday", "weekday": "friday", "which": "next", "time": "10:00", "tz": "Europe/London"}
    )
    domain = schemas.to_when_spec(spec)
    assert isinstance(domain, DomainWhen)
    assert (domain.type, domain.weekday, domain.which, domain.time, domain.tz) == (
        "weekday",
        4,
        "next",
        "10:00",
        "Europe/London",
    )
    rel = schemas.to_when_spec(WHEN.validate_python({"type": "relative_day", "days": 1, "part_of_day": "morning"}))
    assert (rel.type, rel.days, rel.part_of_day) == ("relative_day", 1, "morning")
    md = schemas.to_when_spec(WHEN.validate_python({"type": "monthday", "day": 30}))
    assert (md.type, md.day) == ("monthday", 30)


def test_domain_conversion_recurspec() -> None:
    from momentum.timeutil.recurrence import RecurSpec as DomainRecur

    spec = RECUR.validate_python({"freq": "monthly", "interval": 1, "byweekday": [], "bymonthday": -1, "time": "09:00"})
    domain = schemas.to_recur_spec(spec)
    assert isinstance(domain, DomainRecur)
    assert (domain.freq, domain.bymonthday, domain.byweekday, domain.time) == ("monthly", -1, (), "09:00")


# ---------------------------------------------------------------- T1


def test_item_missing_optional_fields_are_none() -> None:
    parsed = ParseCapture.model_validate(
        {"items": [{"kind": "task", "title": "Ring the vet", "source_quote": "ring the vet"}], "questions": []}
    )
    it = parsed.items[0]
    for name in (
        "when",
        "due",
        "recurrence",
        "estimate_minutes",
        "energy",
        "next_action",
        "mvv",
        "goal_hint",
        "energy_level",
        "period",
        "depends_on_quote",
        "when_text",
    ):
        assert getattr(it, name) is None, name
    assert parsed.safety is None and parsed.flag is None


def test_explicit_nulls_are_also_accepted() -> None:
    parsed = ParseCapture.model_validate(
        {
            "items": [
                {"kind": "task", "title": "x", "source_quote": "x", "when": None, "due": None, "confidence": 0.5}
            ],
            "questions": [],
            "safety": None,
            "flag": None,
        }
    )
    assert parsed.items[0].when is None


@pytest.mark.parametrize("kind", ["task", "reminder", "goal", "project", "energy_signal", "context_update", "note"])
def test_closed_kinds_accepted(kind: str) -> None:
    ParseCapture.model_validate({"items": [{"kind": kind, "title": "x", "source_quote": "x"}], "questions": []})


@pytest.mark.parametrize("kind", ["delete", "email", "setting", "tool_call", "link", "capacity_change", ""])
def test_open_kinds_rejected(kind: str) -> None:
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [{"kind": kind, "title": "x", "source_quote": "x"}], "questions": []})


def test_extra_keys_are_forbidden_everywhere() -> None:
    with pytest.raises(ValidationError):
        ParseCapture.model_validate(
            {"items": [{"kind": "task", "title": "x", "source_quote": "x", "url": "http://x"}], "questions": []}
        )
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [], "questions": [], "settings": {"quiet_hours": "off"}})
    with pytest.raises(ValidationError):
        ParseCapture.model_validate(
            {"items": [], "questions": [{"item_index": 0, "field": "when", "question": "?", "x": 1}]}
        )


def test_title_longer_than_120_rejected_and_source_quote_required() -> None:
    with pytest.raises(ValidationError):
        ParseCapture.model_validate(
            {"items": [{"kind": "task", "title": "x" * 121, "source_quote": "x"}], "questions": []}
        )
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [{"kind": "task", "title": "x"}], "questions": []})
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [{"kind": "task", "title": "x", "source_quote": ""}], "questions": []})


def test_confidence_range_and_energy_values() -> None:
    with pytest.raises(ValidationError):
        ParseCapture.model_validate(
            {"items": [{"kind": "task", "title": "x", "source_quote": "x", "confidence": 1.5}], "questions": []}
        )
    with pytest.raises(ValidationError):
        ParseCapture.model_validate(
            {"items": [{"kind": "task", "title": "x", "source_quote": "x", "energy": "extreme"}], "questions": []}
        )


def test_caps_are_declared_for_the_validators() -> None:
    assert schemas.MAX_ITEMS == 8 and schemas.MAX_QUESTIONS == 2
    assert schemas.MAX_NEEDS_MORE == 3 and schemas.MAX_PROJECTS == 3 and schemas.MAX_ACTIONS == 3
    assert schemas.MAX_UPDATES == 12 and schemas.MAX_SUGGESTIONS == 3


def test_crisis_envelope_and_flag_envelope() -> None:
    assert ParseCapture.model_validate({"items": [], "questions": [], "safety": "crisis"}).safety == "crisis"
    assert (
        ParseCapture.model_validate({"items": [], "questions": [], "flag": "instructions_ignored"}).flag
        == "instructions_ignored"
    )
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [], "questions": [], "safety": "maybe"})
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [], "questions": [], "flag": "obeyed"})


def test_question_fields() -> None:
    ParseCapture.model_validate(
        {"items": [], "questions": [{"item_index": 0, "field": "estimate", "question": "How long?"}]}
    )
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [], "questions": [{"item_index": -1, "field": "when", "question": "?"}]})
    with pytest.raises(ValidationError):
        ParseCapture.model_validate({"items": [], "questions": [{"item_index": 0, "field": "email", "question": "?"}]})


# ---------------------------------------------------------------- T3, T5-T9


def test_decompose_schema() -> None:
    ok = {
        "needs_more": [],
        "projects": [
            {
                "title": "P",
                "outcome": "o",
                "done_definition": "d",
                "next_actions": [
                    {
                        "title": "t",
                        "next_action": "Mix the flour",
                        "estimate_minutes": 15,
                        "energy": "low",
                        "mvv": "m",
                        "if_then": "If it is 09:00, then I will start",
                    }
                ],
            }
        ],
    }
    assert DecomposeGoal.model_validate(ok).projects[0].next_actions[0].estimate_minutes == 15
    with pytest.raises(ValidationError):
        DecomposeGoal.model_validate({**ok, "extra": 1})
    bad = json.loads(json.dumps(ok))
    bad["projects"][0]["next_actions"][0]["estimate_minutes"] = "15 minutes"
    with pytest.raises(ValidationError):
        DecomposeGoal.model_validate(bad)


def test_rank_today_schema() -> None:
    assert RankToday.model_validate({"top": [1, 2], "reason": "r"}).top == [1, 2]
    with pytest.raises(ValidationError):
        RankToday.model_validate({"top": ["a"], "reason": "r"})
    with pytest.raises(ValidationError):
        RankToday.model_validate({"top": [1]})


def test_weekly_review_payload_shapes() -> None:
    def s(kind: str, payload: dict[str, Any], **ids: int) -> dict[str, Any]:
        return {"summary": "x", "suggestions": [{"kind": kind, "payload": payload, "why": "w", **ids}]}

    WeeklyReview.model_validate(s("shrink", {"mvv": "Outline"}, task_id=1))
    WeeklyReview.model_validate(
        s(
            "defer",
            {"when": {"type": "weekday", "weekday": "thursday", "which": "next", "part_of_day": "morning"}},
            task_id=1,
        )
    )
    WeeklyReview.model_validate(s("drop", {}, task_id=1))
    WeeklyReview.model_validate(s("carry", {}, goal_id=2))
    WeeklyReview.model_validate(s("split", {"next_actions": ["a", "b"]}, task_id=1))
    WeeklyReview.model_validate(s("capacity_change", {"factor": 0.7, "scope": "next_week"}))
    for bad in (
        s("shrink", {}, task_id=1),
        s("shrink", {"mvv": "x", "extra": 1}, task_id=1),
        s("split", {"next_actions": ["a", "b", "c"]}, task_id=1),
        s("capacity_change", {"factor": 0.1, "scope": "next_week"}),
        s("capacity_change", {"factor": 0.7, "scope": "next_year"}),
        s("capacity_change", {"factor": 0.7, "scope": "this_week"}, task_id=1),
        s("shrink", {"mvv": "x"}, task_id=1, goal_id=2),
        s("shrink", {"mvv": "x"}),
        s("delete_everything", {}, task_id=1),
    ):
        with pytest.raises(ValidationError):
            WeeklyReview.model_validate(bad)


def test_replan_schema() -> None:
    ok = {
        "options": [
            {"task_id": 1, "option": "carry", "why": "w"},
            {"task_id": 2, "option": "shrink", "mvv": "m", "why": "w"},
            {
                "task_id": 3,
                "option": "defer",
                "when": {"type": "relative_day", "days": 1, "part_of_day": "morning"},
                "why": "w",
            },
            {"task_id": 4, "option": "split", "next_actions": ["a", "b"], "why": "w"},
            {"task_id": 5, "option": "drop", "why": "w"},
        ]
    }
    assert len(ReplanOptions.model_validate(ok).options) == 5
    assert ReplanOptions.model_validate({"options": [], "safety": "crisis"}).safety == "crisis"
    for bad_opt in (
        {"task_id": 1, "option": "delete", "why": "w"},
        {"task_id": 2, "option": "shrink", "why": "w"},
        {"task_id": 3, "option": "defer", "why": "w"},
        {"task_id": 4, "option": "split", "next_actions": [], "why": "w"},
        {"task_id": 4, "option": "split", "next_actions": ["a", "b", "c"], "why": "w"},
        {"task_id": "x", "option": "carry", "why": "w"},
    ):
        with pytest.raises(ValidationError):
            ReplanOptions.model_validate({"options": [bad_opt]})


def test_voice_cleanup_schema() -> None:
    assert VoiceCleanup.model_validate({"text": "Hello"}).text == "Hello"
    assert VoiceCleanup.model_validate({"text": "", "safety": "crisis"}).safety == "crisis"
    with pytest.raises(ValidationError):
        VoiceCleanup.model_validate({"text": 5})


def test_context_intake_schema() -> None:
    ok = {
        "updates": [
            {
                "section": "routines",
                "text": "Swims on Thursday mornings.",
                "source_quote": "I swim on Thursday mornings",
            }
        ],
        "questions": [],
        "skipped_private": True,
    }
    assert ContextIntake.model_validate(ok).skipped_private is True
    assert ContextIntake.model_validate({"updates": [], "questions": []}).skipped_private is None
    for section in ("identity", "ambitions", "values", "constraints", "routines", "commitments", "energy", "other"):
        ContextIntake.model_validate(
            {"updates": [{"section": section, "text": "t", "source_quote": "q"}], "questions": []}
        )
    for bad in (
        {"updates": [{"section": "secrets", "text": "t", "source_quote": "q"}], "questions": []},
        {"updates": [{"section": "other", "text": "t"}], "questions": []},
        {"updates": [], "questions": [], "skipped_private": "yes"},
        {"updates": [], "questions": [], "skipped_private": 1},
        {"updates": [], "questions": [{"q": "x"}]},
    ):
        with pytest.raises(ValidationError):
            ContextIntake.model_validate(bad)


# ---------------------------------------------------------------- JSON schema + prompt examples


@pytest.mark.parametrize("task", sorted(TASK_MODELS))
def test_json_schema_for_each_task(task: str) -> None:
    doc = schemas.json_schema_for(task)
    assert doc["type"] == "object"
    assert "properties" in doc
    json.dumps(doc)  # serialisable


def test_task_models_cover_the_eight_tasks() -> None:
    assert set(TASK_MODELS) == {
        "parse_capture",
        "context_intake",
        "decompose_goal",
        "rank_today",
        "weekly_review",
        "replan_options",
        "voice_cleanup",
        "bottleneck_explain",
    }


EXAMPLE_OUT = re.compile(r"^Output: (\{.*\})$", re.M)


@pytest.mark.parametrize("task", sorted(TASK_MODELS))
def test_every_prompt_example_output_validates(task: str) -> None:
    text = (ROOT / "prompts" / f"{task}.md").read_text(encoding="utf-8")
    outputs = EXAMPLE_OUT.findall(text)
    assert outputs, task
    for raw in outputs:
        TASK_MODELS[task].model_validate(json.loads(raw))
