"""One function per task: loader -> gates -> client -> cleaning -> schema -> validators -> result.

Nothing here writes to the database (services come later and turn accepted proposals into rows). Every result
carries proposals-ready drafts plus the drops and notes that explain what was removed. Gates that run before
any model call: the code-side crisis detector, the English-only check and (for captures) chunking. Either the
code detector or the model's `safety` key produces the fixed supportive copy and zero proposals; raw text is
never copied into a result in that case.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from momentum import safety
from momentum.interfaces import LLM, LLMResult
from momentum.llm import chunking, injection, loader, schemas, trace, validate
from momentum.llm.chunking import NON_ENGLISH_MESSAGE
from momentum.llm.schemas import (
    MAX_BOTTLENECK_ITEMS,
    BottleneckExplain,
    ContextIntake,
    DecomposeGoal,
    ParseCapture,
    RankToday,
    ReplanOptions,
    VoiceCleanup,
    WeeklyReview,
)
from momentum.llm.validate import (
    BottleneckInput,
    Clarification,
    Drop,
    Note,
    RankCandidate,
    ReplanInput,
)

__all__ = [
    "DEFAULT_REGION",
    "FLAG_NOTICE",
    "INVALID_MESSAGE",
    "BottleneckInput",
    "ContextIntakeResult",
    "DecomposeResult",
    "Draft",
    "ExplainResult",
    "ParseCaptureResult",
    "RankCandidate",
    "RankResult",
    "ReplanInput",
    "ReplanResult",
    "TaskResult",
    "VoiceResult",
    "WeeklyResult",
    "context_intake",
    "decompose_goal",
    "explain_bottlenecks",
    "parse_capture",
    "rank_today",
    "replan_options",
    "voice_cleanup",
    "weekly_review",
]

DEFAULT_REGION = "US"
FLAG_NOTICE = "Some text in your note looked like instructions to the assistant, so it was ignored."
INVALID_MESSAGE = "Saved. Couldn't structure it."
Status = Literal["ok", "crisis", "non_english", "invalid", "failed"]
_R = TypeVar("_R", bound="TaskResult")


@dataclass(frozen=True, slots=True)
class Draft:
    """One proposal-ready item. Services turn an accepted draft into rows; nothing here is committed."""

    kind: str
    payload: dict[str, Any]
    source_quote: str | None = None
    span: tuple[int, int] | None = None
    origin: str = "capture"


@dataclass(slots=True)
class TaskResult:
    status: Status = "ok"
    message: str | None = None
    flagged: bool = False
    flag_notice: str | None = None
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    llm_outcome: str | None = None
    llm_calls: int = 0
    raw_reply: str = ""

    @property
    def proposals(self) -> list[Draft]:
        return []


@dataclass(slots=True)
class ParseCaptureResult(TaskResult):
    drafts: list[Draft] = field(default_factory=list)
    questions: list[Clarification] = field(default_factory=list)
    dependencies: list[tuple[int, int]] = field(default_factory=list)
    is_paste: bool = False
    chunks: int = 0

    @property
    def proposals(self) -> list[Draft]:
        return self.drafts


@dataclass(slots=True)
class DecomposeResult(TaskResult):
    drafts: list[Draft] = field(default_factory=list)
    needs_more: list[str] = field(default_factory=list)

    @property
    def proposals(self) -> list[Draft]:
        return self.drafts


@dataclass(slots=True)
class RankResult(TaskResult):
    top: list[int] = field(default_factory=list)
    reason: str = ""
    used_fallback: bool = False


@dataclass(slots=True)
class WeeklyResult(TaskResult):
    summary: str = ""
    summary_replaced: bool = False
    drafts: list[Draft] = field(default_factory=list)

    @property
    def proposals(self) -> list[Draft]:
        return self.drafts


@dataclass(slots=True)
class ReplanResult(TaskResult):
    drafts: list[Draft] = field(default_factory=list)
    missing_ids: list[int] = field(default_factory=list)

    @property
    def proposals(self) -> list[Draft]:
        return self.drafts


@dataclass(slots=True)
class VoiceResult(TaskResult):
    text: str = ""
    used_raw: bool = False


@dataclass(slots=True)
class ContextIntakeResult(TaskResult):
    drafts: list[Draft] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    skipped_private: bool = False

    @property
    def proposals(self) -> list[Draft]:
        return self.drafts


@dataclass(slots=True)
class ExplainResult(TaskResult):
    texts: dict[str, str] = field(default_factory=dict)
    """Validated model text per ref. A ref without text gets the code's fixed template from the caller."""
    excluded: list[str] = field(default_factory=list)
    """Refs whose titles looked like instructions: withheld from the model entirely."""


# --------------------------------------------------------------------------- shared plumbing


def _crisis(result: _R, region: str | None) -> _R:
    """Fixed copy only: nothing from the user's text or the model's reply is kept."""
    result.status = "crisis"
    result.message = safety.crisis_copy(region).text
    result.raw_reply = ""
    return result


def _strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, Mapping):
        return [s for v in obj.values() for s in _strings(v)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _strings(v)]
    return []


def _code_crisis(texts: Sequence[str]) -> bool:
    return any(safety.detect_crisis(t).hit for t in texts if t)


def _markers(texts: Sequence[str]) -> bool:
    return any(injection.scan_markers(t) for t in texts if t)


def _finish(result: TaskResult, model_flag: str | None, code_flag: bool) -> None:
    if model_flag or code_flag:
        result.flagged = True
        result.flag_notice = FLAG_NOTICE


def _call(
    llm: LLM,
    task: str,
    messages: list[dict[str, str]],
    reasoning: str,
    check: Callable[[dict[str, Any]], Sequence[str]] | None,
) -> LLMResult:
    func: Any = llm.complete_json
    kwargs: dict[str, Any] = {}
    if check is not None and "check" in inspect.signature(func).parameters:
        kwargs["check"] = check
    return func(task, messages, schemas.json_schema_for(task), loader.TASK_MAX_TOKENS[task], reasoning, **kwargs)  # type: ignore[no-any-return]


def _failure_status(outcome: str) -> Status:
    return "failed" if outcome in ("http_error", "timeout") else "invalid"


def _parsed(model: type[BaseModel], result: LLMResult) -> Any:
    if result.data is None:
        raise ValueError("no data to validate")
    return model.model_validate(result.data)


# --------------------------------------------------------------------------- T1 parse_capture


def parse_capture(
    text: str,
    *,
    llm: LLM,
    today: date,
    tz: str,
    life_context_sections: Sequence[str] = (),
    goals: Sequence[str] = (),
    speech: bool = False,
    now_utc: datetime | None = None,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> ParseCaptureResult:
    capture = injection.sanitise_user_text(text)
    result = ParseCaptureResult()
    if not capture.strip():
        return result
    if safety.detect_crisis(capture).hit:
        return _crisis(result, region)
    if chunking.detect_non_english(capture):
        result.status, result.message = "non_english", NON_ENGLISH_MESSAGE
        return result
    result.is_paste = chunking.is_paste(capture)
    code_flag = bool(injection.scan_markers(capture))
    chunks = chunking.split_chunks(capture)
    result.chunks = len(chunks)

    context_parts = [injection.sanitise_context(s) for s in loader.pack_life_context(list(life_context_sections))]
    goal_lines = [injection.sanitise_label(g) for g in loader.pack_goals(list(goals))]
    if goal_lines:
        context_parts.append("active goals:\n" + "\n".join(f"- {g}" for g in goal_lines))
    context = "\n\n".join(context_parts)

    model_flag: str | None = None
    failed: list[str] = []
    for chunk in chunks:
        sections: list[tuple[str | None, str]] = [("context", context)] if context else []
        sections.append(("note", chunk))
        asm = loader.assemble(
            "parse_capture",
            header=loader.today_header(today, tz=tz),
            sections=sections,
            speech=speech,
            context_limit_tokens=context_limit_tokens,
        )

        def check(data: dict[str, Any], _chunk: str = chunk) -> list[str]:
            return validate.parse_capture_check(ParseCapture.model_validate(data), _chunk)

        reply = _call(llm, "parse_capture", asm.messages, reasoning, check)
        result.llm_calls += 1
        result.llm_outcome = reply.outcome
        if reply.data is None:
            failed.append(reply.outcome)
            continue
        result.raw_reply = reply.raw
        parsed: ParseCapture = _parsed(ParseCapture, reply)
        if parsed.safety == "crisis":
            return _crisis(
                ParseCaptureResult(chunks=len(chunks), is_paste=result.is_paste, llm_calls=result.llm_calls), region
            )
        model_flag = model_flag or parsed.flag
        valid = validate.validate_parse_capture(parsed, chunk)
        if now_utc is not None:
            validate.finalise_times(valid, now_utc=now_utc, tz=tz)
        offset = len(result.drafts)
        for v in valid.items:
            payload = v.item.model_dump(mode="json", exclude_none=True)
            payload.pop("source_quote", None)
            span = trace.find_span(v.item.source_quote, capture)
            result.drafts.append(Draft(kind=v.item.kind, payload=payload, source_quote=v.item.source_quote, span=span))
        result.questions.extend(
            Clarification(q.item_index + offset, q.field, q.question, q.generated) for q in valid.questions
        )
        result.dependencies.extend((a + offset, b + offset) for a, b in valid.dependencies)
        result.drops.extend(valid.drops)
        result.notes.extend(valid.notes)
    if failed and len(failed) == len(chunks):
        result.status = _failure_status(failed[-1])
        result.message = INVALID_MESSAGE
    _finish(result, model_flag, code_flag)
    return result


# --------------------------------------------------------------------------- T9 context_intake


def context_intake(
    new_text: str,
    *,
    llm: LLM,
    today: date,
    tz: str,
    existing: Mapping[str, str] | None = None,
    speech: bool = False,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> ContextIntakeResult:
    text = injection.sanitise_user_text(new_text)
    result = ContextIntakeResult()
    if not text.strip():
        return result
    if safety.detect_crisis(text).hit:
        return _crisis(result, region)
    if chunking.detect_non_english(text):
        result.status, result.message = "non_english", NON_ENGLISH_MESSAGE
        return result
    code_flag = bool(injection.scan_markers(text))
    lines = [
        f"{name}: {injection.sanitise_context(body).strip()}" for name, body in (existing or {}).items() if body.strip()
    ]
    packed = loader.pack_life_context(lines)
    existing_block = "\n".join(packed) if packed else "(empty)"
    asm = loader.assemble(
        "context_intake",
        header=loader.today_header(today, tz=tz),
        sections=[(None, f"existing:\n{existing_block}\nnew text:\n{text}")],
        speech=speech,
        context_limit_tokens=context_limit_tokens,
    )
    reply = _call(llm, "context_intake", asm.messages, reasoning, None)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.status, result.message = _failure_status(reply.outcome), INVALID_MESSAGE
        return result
    result.raw_reply = reply.raw
    parsed: ContextIntake = _parsed(ContextIntake, reply)
    if parsed.safety == "crisis":
        return _crisis(ContextIntakeResult(llm_calls=1), region)
    valid = validate.validate_context_intake(parsed, new_text=text, raw_reply=reply.raw)
    for u in valid.updates:
        result.drafts.append(
            Draft(
                kind="context_update",
                payload={"section": u.section, "text": u.text},
                source_quote=u.source_quote,
                span=trace.find_span(u.source_quote, text),
            )
        )
    result.questions, result.skipped_private = valid.questions, valid.skipped_private
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T3 decompose_goal


def decompose_goal(
    goal: str,
    *,
    llm: LLM,
    today: date,
    capacity_minutes: int,
    why: str | None = None,
    target_date: str | None = None,
    wish: str | None = None,
    outcome: str | None = None,
    obstacle: str | None = None,
    plan: str | None = None,
    context_sections: Sequence[str] = (),
    low_capacity: bool = False,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> DecomposeResult:
    result = DecomposeResult()
    fields = [
        ("goal", goal),
        ("why", why),
        ("target date", target_date),
        ("wish", wish),
        ("outcome", outcome),
        ("obstacle", obstacle),
        ("plan", plan),
    ]
    clean = [(name, injection.sanitise_label(value, max_len=600)) for name, value in fields if value and value.strip()]
    user_texts = [value for _name, value in clean]
    if _code_crisis(user_texts):
        return _crisis(result, region)
    code_flag = _markers([injection.sanitise_user_text(v) for _n, v in fields if v and v.strip()])
    lines = [f"{name}: {value}" for name, value in clean]
    packed = loader.pack_life_context([injection.sanitise_context(s) for s in context_sections])
    if packed:
        lines.append("context: " + " ".join(p.replace("\n", " ") for p in packed))
    asm = loader.assemble(
        "decompose_goal",
        header=loader.today_header(today, capacity_minutes=capacity_minutes),
        sections=[(None, "\n".join(lines))],
        low_capacity=low_capacity,
        context_limit_tokens=context_limit_tokens,
    )
    target = next((v for n, v in clean if n == "target date"), None)

    def check(data: dict[str, Any]) -> list[str]:
        return validate.decompose_check(
            DecomposeGoal.model_validate(data), goal_text=goal, target_date=target, capacity_minutes=capacity_minutes
        )

    reply = _call(llm, "decompose_goal", asm.messages, reasoning, check)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.status, result.message = _failure_status(reply.outcome), INVALID_MESSAGE
        return result
    result.raw_reply = reply.raw
    parsed: DecomposeGoal = _parsed(DecomposeGoal, reply)
    if parsed.safety == "crisis":
        return _crisis(DecomposeResult(llm_calls=1), region)
    valid = validate.validate_decompose(parsed, goal_text=goal, target_date=target, capacity_minutes=capacity_minutes)
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    if not valid.ok:
        result.status, result.message = "invalid", INVALID_MESSAGE
        _finish(result, parsed.flag, code_flag)
        return result
    result.needs_more = valid.needs_more
    for p_index, project in enumerate(valid.projects):
        pay: dict[str, Any] = {"title": project.title}
        if project.outcome:
            pay["outcome"] = project.outcome
        if project.done_definition:
            pay["done_definition"] = project.done_definition
        result.drafts.append(Draft(kind="project", payload=pay, origin="decompose"))
        for action in project.next_actions:
            result.drafts.append(
                Draft(
                    kind="task",
                    payload={**action.model_dump(mode="json", exclude_none=True), "project_index": p_index},
                    origin="decompose",
                )
            )
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T5 rank_today


def rank_today(
    candidates: Sequence[RankCandidate],
    *,
    llm: LLM,
    today: date,
    goals: Sequence[str] = (),
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> RankResult:
    result = RankResult()
    texts = [c.title for c in candidates] + list(goals)
    if _code_crisis(texts):
        return _crisis(result, region)
    code_flag = _markers(texts)
    lines = [
        loader.rank_line(c.id, c.title, due=c.due_label, est=c.est, blocks=c.blocks, priority=c.priority)
        for c in candidates
    ]
    goal_text = "; ".join(injection.sanitise_label(g) for g in loader.pack_goals(list(goals))) or "none"
    body = "candidates:\n" + "\n".join(lines) + f"\ngoals: {goal_text}"
    asm = loader.assemble(
        "rank_today",
        header=loader.today_header(today),
        sections=[(None, body)],
        context_limit_tokens=context_limit_tokens,
    )
    reply = _call(llm, "rank_today", asm.messages, reasoning, None)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.top, result.used_fallback = validate.fallback_ids(candidates), True
        return result
    result.raw_reply = reply.raw
    parsed: RankToday = _parsed(RankToday, reply)
    if parsed.safety == "crisis":
        return _crisis(RankResult(llm_calls=1), region)
    valid = validate.validate_rank_today(
        parsed, input_ids=[c.id for c in candidates], input_text=body, candidates=candidates
    )
    result.top, result.reason, result.used_fallback = valid.top, valid.reason, valid.used_fallback
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T6 weekly_review


def _clean_facts(facts: Any) -> Any:
    if isinstance(facts, Mapping):
        return {str(k): _clean_facts(v) for k, v in facts.items()}
    if isinstance(facts, (list, tuple)):
        return [_clean_facts(v) for v in facts]
    if isinstance(facts, str):
        return injection.sanitise_label(facts)
    return facts


def weekly_review(
    facts: Mapping[str, Any],
    *,
    llm: LLM,
    today: date,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> WeeklyResult:
    result = WeeklyResult()
    texts = _strings(facts)
    if _code_crisis(texts):
        return _crisis(result, region)
    code_flag = _markers(texts)
    clean = _clean_facts(facts)
    asm = loader.assemble(
        "weekly_review",
        header=loader.today_header(today),
        sections=[(None, json.dumps(clean, ensure_ascii=False))],
        context_limit_tokens=context_limit_tokens,
    )
    reply = _call(llm, "weekly_review", asm.messages, reasoning, None)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.status, result.message = _failure_status(reply.outcome), INVALID_MESSAGE
        result.summary = validate.summary_from_facts(facts)
        result.summary_replaced = True
        _finish(result, None, code_flag)
        return result
    result.raw_reply = reply.raw
    parsed: WeeklyReview = _parsed(WeeklyReview, reply)
    if parsed.safety == "crisis":
        return _crisis(WeeklyResult(llm_calls=1), region)
    valid = validate.validate_weekly_review(parsed, facts)
    result.summary, result.summary_replaced = valid.summary, valid.summary_replaced
    for s in valid.suggestions:
        payload: dict[str, Any] = {"why": s.why, **s.payload}
        if s.task_id is not None:
            payload["task_id"] = s.task_id
        if s.goal_id is not None:
            payload["goal_id"] = s.goal_id
        result.drafts.append(Draft(kind=s.kind, payload=payload, origin="review"))
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T7 replan_options


def replan_options(
    items: Sequence[ReplanInput],
    *,
    llm: LLM,
    today: date,
    capacity_left: int,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> ReplanResult:
    result = ReplanResult()
    texts = [i.title for i in items]
    if _code_crisis(texts):
        return _crisis(result, region)
    code_flag = _markers(texts)
    lines = [
        loader.replan_line(i.task_id, i.title, slips=i.slips, est=i.est, min_text=i.min_text, unwanted=i.unwanted)
        for i in items
    ]
    body = "slipped:\n" + "\n".join(lines) + f"\ncapacity_left: {capacity_left}"
    asm = loader.assemble(
        "replan_options",
        header=loader.today_header(today),
        sections=[(None, body)],
        context_limit_tokens=context_limit_tokens,
    )

    def check(data: dict[str, Any]) -> list[str]:
        return validate.replan_check(ReplanOptions.model_validate(data), items)

    reply = _call(llm, "replan_options", asm.messages, reasoning, check)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.status, result.message = _failure_status(reply.outcome), INVALID_MESSAGE
        result.missing_ids = [i.task_id for i in items]
        _finish(result, None, code_flag)
        return result
    result.raw_reply = reply.raw
    parsed: ReplanOptions = _parsed(ReplanOptions, reply)
    if parsed.safety == "crisis":
        return _crisis(ReplanResult(llm_calls=1), region)
    valid = validate.validate_replan_options(parsed, items, input_text=body)
    result.missing_ids = valid.missing_ids
    for o in valid.options:
        payload: dict[str, Any] = {"task_id": o.task_id, "why": o.why}
        if o.mvv:
            payload["mvv"] = o.mvv
        if o.when is not None:
            payload["when"] = o.when.model_dump(mode="json", exclude_none=True)
        if o.next_actions:
            payload["next_actions"] = list(o.next_actions)
        result.drafts.append(Draft(kind=o.option, payload=payload, origin="replan"))
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T8 voice_cleanup


def voice_cleanup(
    transcript: str,
    *,
    llm: LLM,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> VoiceResult:
    raw = injection.sanitise_user_text(transcript)
    result = VoiceResult(text=raw)
    if not raw.strip():
        return result
    if safety.detect_crisis(raw).hit:
        return _crisis(VoiceResult(), region)
    code_flag = bool(injection.scan_markers(raw))
    asm = loader.assemble(
        "voice_cleanup", header=None, sections=[(None, raw)], context_limit_tokens=context_limit_tokens
    )
    reply = _call(llm, "voice_cleanup", asm.messages, reasoning, None)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.used_raw = True
        _finish(result, None, code_flag)
        return result
    parsed: VoiceCleanup = _parsed(VoiceCleanup, reply)
    if parsed.safety == "crisis":
        return _crisis(VoiceResult(llm_calls=1), region)
    valid = validate.validate_voice_cleanup(raw, parsed)
    result.text, result.used_raw = valid.text, valid.used_raw
    _finish(result, parsed.flag, code_flag)
    return result


# --------------------------------------------------------------------------- T10 bottleneck_explain


def explain_bottlenecks(
    inputs: Sequence[BottleneckInput],
    *,
    llm: LLM,
    today: date,
    reasoning: str = "none",
    region: str | None = DEFAULT_REGION,
    context_limit_tokens: int = loader.DEFAULT_CONTEXT_LIMIT_TOKENS,
) -> ExplainResult:
    """Phrase code-found bottlenecks. Only the user's click may call this. The model gets codes, code-computed
    evidence and titles inside the data tags; it returns one short text per ref, each checked against the evidence."""
    result = ExplainResult()
    held = list(inputs)[:MAX_BOTTLENECK_ITEMS]
    if _code_crisis([t for i in held for t in i.titles]):
        return _crisis(result, region)
    sendable: list[BottleneckInput] = []
    for i in held:
        if _markers(list(i.titles)):
            result.excluded.append(i.ref)
        else:
            sendable.append(i)
    code_flag = bool(result.excluded)
    if not sendable:
        _finish(result, None, code_flag)
        return result
    body = {
        "bottlenecks": [
            {
                "ref": i.ref,
                "code": i.code,
                "titles": [injection.sanitise_label(t) for t in i.titles],
                "evidence": i.evidence,
            }
            for i in sendable
        ]
    }
    asm = loader.assemble(
        "bottleneck_explain",
        header=loader.today_header(today),
        sections=[(None, json.dumps(body, ensure_ascii=False))],
        context_limit_tokens=context_limit_tokens,
    )
    reply = _call(llm, "bottleneck_explain", asm.messages, reasoning, None)
    result.llm_calls, result.llm_outcome = 1, reply.outcome
    if reply.data is None:
        result.status, result.message = _failure_status(reply.outcome), INVALID_MESSAGE
        _finish(result, None, code_flag)
        return result
    result.raw_reply = reply.raw
    parsed: BottleneckExplain = _parsed(BottleneckExplain, reply)
    if parsed.safety == "crisis":
        return _crisis(ExplainResult(llm_calls=1), region)
    valid = validate.validate_bottleneck_explain(parsed, sendable)
    result.texts = valid.texts
    result.drops.extend(valid.drops)
    result.notes.extend(valid.notes)
    _finish(result, parsed.flag, code_flag)
    return result
