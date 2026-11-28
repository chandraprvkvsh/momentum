"""Pydantic models for every task output (docs/PROMPTS.md, ADDENDUM-1 and ADDENDUM-2).

All models forbid unknown keys. Optional keys may be omitted or null. Caps (8 items, 2 questions, ...) are
constants enforced by the validators, which trim and count instead of failing the whole reply. Hybrid time
specs such as {type: monthday, day: 31, month: 12} are rejected by the per-type models.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter, field_validator, model_validator

from momentum.interfaces import WhenSpec as DomainWhen
from momentum.timeutil.recurrence import RecurSpec as DomainRecur

__all__ = [
    "BOTTLENECK_CODES",
    "MAX_ACTIONS",
    "MAX_BOTTLENECK_ITEMS",
    "MAX_ITEMS",
    "MAX_NEEDS_MORE",
    "MAX_PROJECTS",
    "MAX_QUESTIONS",
    "MAX_SUGGESTIONS",
    "MAX_UPDATES",
    "TASK_MODELS",
    "BottleneckExplain",
    "BottleneckText",
    "ContextIntake",
    "DecomposeGoal",
    "Item",
    "ParseCapture",
    "RankToday",
    "RecurSpec",
    "ReplanOption",
    "ReplanOptions",
    "Suggestion",
    "VoiceCleanup",
    "WeeklyReview",
    "WhenSpec",
    "json_schema_for",
    "to_recur_spec",
    "to_when_spec",
]

MAX_ITEMS = 8
MAX_QUESTIONS = 2
MAX_NEEDS_MORE = 3
MAX_PROJECTS = 3
MAX_ACTIONS = 3
MAX_UPDATES = 12
MAX_SUGGESTIONS = 3
MAX_BOTTLENECK_ITEMS = 5
BOTTLENECK_CODES = (
    "repeat_slip",
    "estimate_drift",
    "blocked_chain",
    "dependency_cycle",
    "dependency_inversion",
    "overloaded_days",
    "stalled_project",
    "untouched_goal",
    "deadline_risk",
)

Int = Annotated[int, Field(strict=True)]
TimeStr = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DayPart = Literal["morning", "afternoon", "evening"]
DayPartTonight = Literal["morning", "afternoon", "evening", "tonight"]
Safety = Literal["crisis"]
Flag = Literal["instructions_ignored"]
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_tz(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError("not an IANA time zone name") from exc
    return value


def _check_iso(value: str | None) -> str | None:
    if value is None:
        return None
    if not _ISO.match(value):
        raise ValueError("must be YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("not a real calendar date") from exc
    return value


class _TzMixin(_Strict):
    tz: str | None = None

    @field_validator("tz")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        return _check_tz(value)


# --------------------------------------------------------------------------- WhenSpec forms


class RelativeDay(_TzMixin):
    type: Literal["relative_day"]
    days: Annotated[int, Field(strict=True, ge=0, le=7)]
    time: TimeStr | None = None
    part_of_day: DayPartTonight | None = None


class WeekdayWhen(_TzMixin):
    type: Literal["weekday"]
    weekday: Weekday
    which: Literal["this", "next"] = "this"
    time: TimeStr | None = None
    part_of_day: DayPart | None = None


class Monthday(_TzMixin):
    type: Literal["monthday"]
    day: Annotated[int, Field(strict=True, ge=1, le=31)]
    time: TimeStr | None = None


class Offset(_TzMixin):
    type: Literal["offset"]
    days: Annotated[int, Field(strict=True, ge=0, le=3650)] = 0
    hours: Annotated[int, Field(strict=True, ge=0, le=10000)] = 0
    minutes: Annotated[int, Field(strict=True, ge=0, le=100000)] = 0
    time: TimeStr | None = None


class MonthWhen(_TzMixin):
    type: Literal["month"]
    month: Annotated[int, Field(strict=True, ge=1, le=12)]
    year: Annotated[int, Field(strict=True, ge=2000, le=2200)] | None = None
    edge: Literal["start", "end", "unclear"] = "unclear"


class DateWhen(_TzMixin):
    type: Literal["date"]
    date: str
    time: TimeStr | None = None
    part_of_day: DayPart | None = None

    @field_validator("date")
    @classmethod
    def _date(cls, value: str) -> str:
        checked = _check_iso(value)
        if checked is None:
            raise ValueError("date is required")
        return checked


WhenSpec = Annotated[
    RelativeDay | WeekdayWhen | Monthday | Offset | MonthWhen | DateWhen,
    Field(discriminator="type"),
]
_WHEN_ADAPTER: TypeAdapter[Any] = TypeAdapter(WhenSpec)


class RecurSpec(_TzMixin):
    freq: Literal["daily", "weekly", "monthly"]
    interval: Annotated[int, Field(strict=True, ge=1, le=365)] = 1
    byweekday: list[Literal["MO", "TU", "WE", "TH", "FR", "SA", "SU"]] = Field(default_factory=list)
    bymonthday: Annotated[int, Field(strict=True)] | None = None
    time: TimeStr | None = None
    part_of_day: DayPart | None = None
    until: str | None = None
    count: Annotated[int, Field(strict=True, ge=1, le=10000)] | None = None

    @field_validator("bymonthday")
    @classmethod
    def _bymonthday(cls, value: int | None) -> int | None:
        if value is not None and not (1 <= value <= 31 or value == -1):
            raise ValueError("bymonthday must be 1-31 or -1")
        return value

    @field_validator("until")
    @classmethod
    def _until(cls, value: str | None) -> str | None:
        return _check_iso(value)


# --------------------------------------------------------------------------- T1 parse_capture


class Item(_Strict):
    kind: Literal["task", "reminder", "goal", "project", "energy_signal", "context_update", "note"]
    title: Annotated[str, Field(min_length=1, max_length=120)]
    source_quote: Annotated[str, Field(min_length=1)]
    when_text: str | None = None
    when: WhenSpec | None = None
    due: WhenSpec | None = None
    recurrence: RecurSpec | None = None
    estimate_minutes: Int | None = None
    energy: Literal["low", "medium", "high"] | None = None
    next_action: str | None = None
    mvv: str | None = None
    goal_hint: str | None = None
    energy_level: Literal["low", "very_low"] | None = None
    period: Literal["today", "this_week"] | None = None
    depends_on_quote: str | None = None
    confidence: Annotated[float, Field(ge=0.0, le=1.0)] = 0.5


class Question(_Strict):
    item_index: Annotated[int, Field(strict=True, ge=0)]
    field: Literal["when", "due", "estimate"]
    question: Annotated[str, Field(min_length=1, max_length=300)]


class ParseCapture(_Strict):
    items: list[Item] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T3 decompose_goal


class NextAction(_Strict):
    title: str
    next_action: str
    estimate_minutes: Int
    energy: Literal["low", "medium", "high"] | None = None
    mvv: str | None = None
    if_then: str | None = None


class Project(_Strict):
    title: str
    outcome: str | None = None
    done_definition: str | None = None
    next_actions: list[NextAction] = Field(default_factory=list)


class DecomposeGoal(_Strict):
    needs_more: list[str] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T5 rank_today


class RankToday(_Strict):
    top: list[Int]
    reason: str
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T6 weekly_review


class Suggestion(_Strict):
    kind: Literal["shrink", "defer", "drop", "split", "capacity_change", "carry"]
    task_id: Int | None = None
    goal_id: Int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    why: str

    @model_validator(mode="after")
    def _shape(self) -> Suggestion:
        if self.kind == "capacity_change":
            if self.task_id is not None or self.goal_id is not None:
                raise ValueError("capacity_change carries no id")
        elif (self.task_id is None) == (self.goal_id is None):
            raise ValueError("exactly one of task_id and goal_id is required")
        payload = self.payload
        if self.kind == "shrink":
            if set(payload) != {"mvv"} or not isinstance(payload["mvv"], str) or not payload["mvv"].strip():
                raise ValueError("shrink payload must be {mvv}")
        elif self.kind == "defer":
            if set(payload) != {"when"}:
                raise ValueError("defer payload must be {when}")
            self.payload = {"when": _WHEN_ADAPTER.validate_python(payload["when"]).model_dump(exclude_none=True)}
        elif self.kind in ("drop", "carry"):
            if payload:
                raise ValueError("payload must be empty")
        elif self.kind == "split":
            steps = payload.get("next_actions")
            if set(payload) != {"next_actions"} or not isinstance(steps, list) or not 1 <= len(steps) <= 2:
                raise ValueError("split payload must be {next_actions} with 1 or 2 steps")
            if not all(isinstance(s, str) and s.strip() for s in steps):
                raise ValueError("split steps must be text")
        else:
            factor, scope = payload.get("factor"), payload.get("scope")
            ok = (
                set(payload) == {"factor", "scope"}
                and isinstance(factor, (int, float))
                and not isinstance(factor, bool)
            )
            if not ok or not 0.2 <= float(factor) <= 1.0 or scope not in ("this_week", "next_week"):  # type: ignore[arg-type]
                raise ValueError("capacity_change payload must be {factor 0.2-1.0, scope this_week|next_week}")
        return self


class WeeklyReview(_Strict):
    summary: str
    suggestions: list[Suggestion] = Field(default_factory=list)
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T7 replan_options


class ReplanOption(_Strict):
    task_id: Int
    option: Literal["carry", "shrink", "defer", "split", "drop"]
    mvv: str | None = None
    when: WhenSpec | None = None
    next_actions: list[str] | None = None
    why: str

    @model_validator(mode="after")
    def _shape(self) -> ReplanOption:
        if self.option == "shrink" and not (self.mvv and self.mvv.strip()):
            raise ValueError("shrink needs mvv")
        if self.option == "defer" and self.when is None:
            raise ValueError("defer needs when")
        if self.option == "split" and not (self.next_actions and 1 <= len(self.next_actions) <= 2):
            raise ValueError("split needs 1 or 2 next_actions")
        keep_mvv, keep_when, keep_steps = self.option == "shrink", self.option == "defer", self.option == "split"
        if not keep_mvv:
            self.mvv = None
        if not keep_when:
            self.when = None
        if not keep_steps:
            self.next_actions = None
        return self


class ReplanOptions(_Strict):
    options: list[ReplanOption] = Field(default_factory=list)
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T8 voice_cleanup


class VoiceCleanup(_Strict):
    text: str
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T9 context_intake


class Update(_Strict):
    section: Literal["identity", "ambitions", "values", "constraints", "routines", "commitments", "energy", "other"]
    text: Annotated[str, Field(min_length=1)]
    source_quote: Annotated[str, Field(min_length=1)]


class ContextIntake(_Strict):
    updates: list[Update] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    skipped_private: StrictBool | None = None
    safety: Safety | None = None
    flag: Flag | None = None


# --------------------------------------------------------------------------- T10 bottleneck_explain


class BottleneckText(_Strict):
    ref: str
    code: Literal[
        "repeat_slip",
        "estimate_drift",
        "blocked_chain",
        "dependency_cycle",
        "dependency_inversion",
        "overloaded_days",
        "stalled_project",
        "untouched_goal",
        "deadline_risk",
    ]
    text: str


class BottleneckExplain(_Strict):
    items: list[BottleneckText] = Field(default_factory=list)
    safety: Safety | None = None
    flag: Flag | None = None


TASK_MODELS: dict[str, type[BaseModel]] = {
    "parse_capture": ParseCapture,
    "context_intake": ContextIntake,
    "decompose_goal": DecomposeGoal,
    "rank_today": RankToday,
    "weekly_review": WeeklyReview,
    "replan_options": ReplanOptions,
    "voice_cleanup": VoiceCleanup,
    "bottleneck_explain": BottleneckExplain,
}


def json_schema_for(task: str) -> dict[str, Any]:
    """JSON Schema for response_format. Optional keys are left out of `required`."""
    return TASK_MODELS[task].model_json_schema()


# --------------------------------------------------------------------------- domain conversion

_WEEKDAY_INDEX = {
    name: i for i, name in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])
}


def to_when_spec(spec: Any) -> DomainWhen:
    """Turn a validated WhenSpec into the dataclass that `resolve_when` takes."""
    data = spec.model_dump(exclude_none=True)
    if data["type"] == "weekday":
        data["weekday"] = _WEEKDAY_INDEX[data["weekday"]]
    return DomainWhen(**data)


def to_recur_spec(spec: RecurSpec) -> DomainRecur:
    """Turn a validated RecurSpec into the timeutil dataclass."""
    data = spec.model_dump(exclude_none=True)
    data["byweekday"] = tuple(data.get("byweekday", ()))
    return DomainRecur(**data)
