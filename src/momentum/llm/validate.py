"""Task validators (docs/PROMPT-CHANGELOG.md, P2 acceptance list items 11-28).

Validators never edit what the user wrote and never guess. They drop, clear or replace model text with
fixed templates, and report every action as a Drop (an item removed, with a reason) or a Note (a field
changed). Semantic failures that deserve one retry are listed in `retry_errors` / the `*_check` helpers.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from momentum.llm import trace
from momentum.llm.copy_rules import TEMPLATES, WHY_BY_KIND, apply_lint, lint
from momentum.llm.injection import find_secrets, sanitise_label, scan_markers
from momentum.llm.schemas import (
    MAX_ACTIONS,
    MAX_ITEMS,
    MAX_NEEDS_MORE,
    MAX_PROJECTS,
    MAX_QUESTIONS,
    MAX_SUGGESTIONS,
    MAX_UPDATES,
    BottleneckExplain,
    ContextIntake,
    DecomposeGoal,
    Item,
    NextAction,
    ParseCapture,
    Project,
    RankToday,
    ReplanOption,
    ReplanOptions,
    Suggestion,
    Update,
    VoiceCleanup,
    WeeklyReview,
)

__all__ = [
    "BottleneckInput",
    "BottleneckValidation",
    "Clarification",
    "ContextValidation",
    "DecomposeValidation",
    "Drop",
    "Note",
    "ParseValidation",
    "RankCandidate",
    "RankValidation",
    "ReplanInput",
    "ReplanValidation",
    "ValidItem",
    "VoiceValidation",
    "WeeklyValidation",
    "bottleneck_text_problem",
    "decompose_check",
    "evidence_numbers",
    "fallback_ids",
    "finalise_times",
    "parse_capture_check",
    "replan_check",
    "summary_from_facts",
    "validate_bottleneck_explain",
    "validate_context_intake",
    "validate_decompose",
    "validate_parse_capture",
    "validate_rank_today",
    "validate_replan_options",
    "validate_voice_cleanup",
    "validate_weekly_review",
]


@dataclass(frozen=True, slots=True)
class Drop:
    """An item that was removed, and why."""

    reason: str
    index: int | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Note:
    """A field that was cleared or replaced, and why."""

    code: str
    index: int | None = None


_URL_OR_EMAIL = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.-]+|://", re.IGNORECASE)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_NUMBER_WORDS = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "twice": 2,
    "thrice": 3,
}
_NUMBER_WORD_RE = re.compile(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b", re.IGNORECASE)


def _has_url_or_email(text: str) -> bool:
    return bool(_URL_OR_EMAIL.search(text))


def _numbers_in_text(text: str, *, words: bool) -> set[float]:
    found = {float(m.group(0)) for m in _NUMBER.finditer(text)}
    if words:
        found |= {float(_NUMBER_WORDS[m.group(1).lower()]) for m in _NUMBER_WORD_RE.finditer(text)}
    return found


def _numbers_ok(text: str, allowed: set[float], *, words: bool = True) -> bool:
    return all(any(abs(n - a) < 1e-9 for a in allowed) for n in _numbers_in_text(text, words=words))


# =============================================================================== parse_capture


@dataclass(frozen=True, slots=True)
class Clarification:
    item_index: int
    field: str
    question: str
    generated: bool = False


@dataclass(slots=True)
class ValidItem:
    item: Item
    span: tuple[int, int] | None
    creates_task: bool


@dataclass(slots=True)
class ParseValidation:
    items: list[ValidItem] = field(default_factory=list)
    questions: list[Clarification] = field(default_factory=list)
    dependencies: list[tuple[int, int]] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    dropped_questions: int = 0


_DEP_STOP = frozenset(
    """
    need needs needed first from the a an to of and then before after for on in at i my we must have has get
    got is it this that with
    """.split()  # noqa: SIM905
)
_RELATIVE_REFERENCE = re.compile(
    r"\b(?:night|day|morning|evening|afternoon|week|hours?|minutes?|mins?)\s+(?:before|after)\b"
    r"(?!\s+(?:tomorrow|yesterday|today)\b)",
    re.IGNORECASE,
)
"""A time given relative to another item ("the night before"): no WhenSpec form can say it, so code asks."""
_EDGE_WORDS = frozenset({"end", "beginning", "start", "early", "late", "first", "last", "middle", "mid"})
_WHEN_QUESTION = "Which day?"
_TIME_QUESTION = "What time?"


def parse_capture_check(parsed: ParseCapture, capture: str) -> list[str]:
    """Retry hints for items whose quote cannot be found in the capture (never echoes the bad quote)."""
    return [
        f"item {i}: source_quote is not an exact stretch of the note; copy it exactly or leave the item out"
        for i, it in enumerate(parsed.items)
        if not trace.quote_in_capture(it.source_quote, capture)
    ]


def _clean_free_text(
    value: str | None, field_name: str, index: int, notes: list[Note], *, lint_it: bool = True
) -> str | None:
    if value is None:
        return None
    if _has_url_or_email(value):
        notes.append(Note(f"url_or_email_cleared:{field_name}", index))
        return None
    text = sanitise_label(value, max_len=300)
    if lint_it:
        text, hits = apply_lint(field_name, text)
        if hits:
            notes.append(Note(f"lint_replaced:{field_name}", index))
    return text or None


def _validate_item(
    index: int, item: Item, capture: str, notes: list[Note]
) -> tuple[Item | None, Drop | None, list[tuple[str, str]]]:
    asks: list[tuple[str, str]] = []
    quote = item.source_quote
    if not trace.quote_in_capture(quote, capture):
        return None, Drop("trace", index), asks
    if scan_markers(quote) or scan_markers(item.title):
        return None, Drop("injection_marker", index), asks

    update: dict[str, Any] = {}
    kind = item.kind
    if kind == "energy_signal":
        if item.energy_level is None:
            return None, Drop("energy_signal_empty", index), asks
        stripped = [
            n
            for n in (
                "when",
                "due",
                "recurrence",
                "when_text",
                "estimate_minutes",
                "next_action",
                "energy",
                "mvv",
                "goal_hint",
            )
            if getattr(item, n) is not None
        ]
        if stripped:
            update.update({n: None for n in stripped})
            notes.append(Note("energy_signal_stripped", index))

    when, due, recurrence, when_text = item.when, item.due, item.recurrence, item.when_text
    if kind != "energy_signal":
        evidence = quote
        if when_text:
            if trace.when_text_tokenwise(when_text, capture):
                evidence = f"{quote} {when_text}"  # verified against the capture, so its time and date words count
            else:
                notes.append(Note("when_untraced", index))
                asks.append(("when", _WHEN_QUESTION))
                when = due = recurrence = None
                update["when_text"] = None
        for name, spec in (("when", when), ("due", due)):
            if spec is None:
                continue
            problems = trace.spec_trace_problems(spec, evidence)
            if problems:
                code = (
                    "time_token_missing"
                    if "time_token_missing" in problems
                    else ("date_tokens_missing" if any(p.startswith("date_") for p in problems) else "spec_untraced")
                )
                notes.append(Note(code, index))
                asks.append((name, _TIME_QUESTION if code == "time_token_missing" else _WHEN_QUESTION))
                if name == "when":
                    when = None
                else:
                    due = None
        if recurrence is not None and trace.spec_trace_problems(recurrence, evidence):
            notes.append(Note("time_token_missing", index))
            asks.append(("when", _TIME_QUESTION))
            recurrence = None
        if (when or due or recurrence) and _RELATIVE_REFERENCE.search(f"{when_text or ''} {quote}"):
            notes.append(Note("relative_reference", index))
            asks.append(("when", _WHEN_QUESTION))
            when = due = recurrence = None
        for name, spec in (("when", when), ("due", due)):
            stated = bool(_EDGE_WORDS & set(trace.tokens(evidence)))
            if spec is not None and spec.type == "month" and spec.edge in ("start", "end") and not stated:
                notes.append(Note("edge_unclear", index))
                spec = spec.model_copy(update={"edge": "unclear"})
                if name == "when":
                    when = spec
                else:
                    due = spec
        update.update({"when": when, "due": due, "recurrence": recurrence})

    title = item.title
    if trace.title_problems(title, capture, quote):
        title = trace.fix_title(title, quote)
        notes.append(Note("title_replaced", index))
    hits = lint(title)
    if hits and not all(h in quote.lower() for h in hits):
        title = trace.fix_title(title, quote)
        notes.append(Note("title_replaced", index))
    title = sanitise_label(title, max_len=120)
    if not title:
        return None, Drop("no_title", index), asks
    update["title"] = title

    for name in ("next_action", "mvv", "goal_hint"):
        value = getattr(item, name)
        if value is not None and name not in update:
            update[name] = _clean_free_text(value, name, index, notes)

    hedged = kind in ("goal", "project", "task") and trace.is_hedged_self_care(quote)
    if hedged:
        kind = "note"
        notes.append(Note("downgraded_to_note", index))
    elif kind == "goal" and not trace.has_intent_phrase(quote):
        if when is not None or due is not None:
            kind = "task"  # a bare deadline is a task the person can confirm, not a lost note
            notes.append(Note("goal_without_intent_to_task", index))
        else:
            kind = "note"
            notes.append(Note("downgraded_to_note", index))
    update["kind"] = kind

    estimate = item.estimate_minutes
    if estimate is not None and not 1 <= estimate <= 1440:
        update["estimate_minutes"] = None
        notes.append(Note("estimate_cleared", index))

    if item.depends_on_quote and not trace.quote_in_capture(item.depends_on_quote, capture):
        update["depends_on_quote"] = None
        notes.append(Note("dependency_dropped", index))

    return item.model_copy(update=update), None, asks


_PREREQ_LEAD = re.compile(
    r"^\s*(?:i\s+|we\s+)?(?:still\s+)?(?:need(?:s|ed)?|must\s+get|have\s+to\s+get|waiting\s+(?:on|for))\s+",
    re.IGNORECASE,
)
_PREREQ_TAIL = re.compile(r"[\s,.;!]*\bfirst\b[\s,.;!]*$", re.IGNORECASE)


def _prerequisite_item(res: ParseValidation, quote: str, capture: str) -> int | None:
    """The model named a prerequisite ("need X first") but made no item for it: propose it as its own task, in the
    person's words, so the dependency is visible instead of vanishing. Returns its index in `res.items`."""
    for index, valid in enumerate(res.items):  # the same prerequisite for two items is added once
        if valid.item.source_quote == quote and valid.item.title.startswith("Get "):
            return index
    lead = _PREREQ_LEAD.match(quote)
    if lead is None:
        return None
    body = _PREREQ_TAIL.sub("", quote[lead.end() :]).strip()
    if not body:
        return None
    item = Item.model_validate(
        {"kind": "task", "title": sanitise_label(f"Get {body}", max_len=120), "source_quote": quote, "confidence": 0.6}
    )
    res.items.append(ValidItem(item=item, span=trace.find_span(quote, capture), creates_task=True))
    return len(res.items) - 1


def _content_words(text: str) -> set[str]:
    return {t for t in trace.tokens(text) if t.isalpha() and len(t) > 1 and t not in _DEP_STOP}


def validate_parse_capture(
    parsed: ParseCapture, capture: str, *, max_items: int = MAX_ITEMS, max_questions: int = MAX_QUESTIONS
) -> ParseValidation:
    res = ParseValidation()
    survivors: list[tuple[int, Item, list[tuple[str, str]]]] = []
    for index, raw in enumerate(parsed.items):
        item, drop, asks = _validate_item(index, raw, capture, res.notes)
        if drop is not None:
            res.drops.append(drop)
        elif item is not None:
            survivors.append((index, item, asks))
    for index, _item, _asks in survivors[max_items:]:
        res.drops.append(Drop("over_cap", index))
    survivors = survivors[:max_items]
    new_index = {old: new for new, (old, _i, _a) in enumerate(survivors)}

    for _old, item, _asks in survivors:
        res.items.append(
            ValidItem(
                item=item,
                span=trace.find_span(item.source_quote, capture),
                creates_task=item.kind in ("task", "reminder"),
            )
        )

    questions: list[Clarification] = []
    seen: set[tuple[int, str]] = set()
    for q in parsed.questions:
        mapped = new_index.get(q.item_index)
        if mapped is None or (mapped, q.field) in seen:
            continue
        seen.add((mapped, q.field))
        text, _hits = apply_lint("question", q.question)
        if _has_url_or_email(text):
            text = TEMPLATES["question"]
        questions.append(Clarification(mapped, q.field, sanitise_label(text, max_len=300)))
    for old, _item, asks in survivors:
        for fld, text in asks:
            if (new_index[old], fld) not in seen:
                seen.add((new_index[old], fld))
                questions.append(Clarification(new_index[old], fld, text, generated=True))

    for old, item, _asks in survivors:
        if not item.depends_on_quote:
            continue
        here = new_index[old]
        wanted = _content_words(item.depends_on_quote)
        best, best_score = None, 1
        for other_old, other, _a in survivors:
            if other_old == old:
                continue
            score = len(wanted & (_content_words(other.source_quote) | _content_words(other.title)))
            if score > best_score:
                best, best_score = new_index[other_old], score
        if best is None and len(res.items) < max_items:
            best = _prerequisite_item(res, item.depends_on_quote, capture)
            if best is not None:
                res.notes.append(Note("prerequisite_added", here))
        if best is not None:
            res.dependencies.append((here, best))
        elif (here, "dependency") not in seen:
            seen.add((here, "dependency"))
            questions.append(
                Clarification(
                    here, "dependency", f"What needs to happen first: “{item.depends_on_quote}”?", generated=True
                )
            )

    res.questions = questions[:max_questions]
    res.dropped_questions = max(0, len(questions) - max_questions)
    return res


# --------------------------------------------------------------------------- code-owned time rules

_DAY_WORDS = frozenset({"today", "tonight", "tomorrow", "tmrw", "tmr"})


def _next_occurrence(month: int, day: int, today: date) -> date:
    for year in range(today.year, today.year + 9):
        try:
            candidate = date(year, month, day)
        except ValueError:  # 29 February in a common year
            continue
        if candidate >= today:
            return candidate
    return date(today.year + 1, month, min(day, 28))


def finalise_times(res: ParseValidation, *, now_utc: datetime, tz: str) -> None:
    """Rules that need the clock (ADDENDUM-2 #4, PROMPTS assumption 2). Edits `res` in place and records notes.

    - A bare clock time with no day word ("call Sam at 4pm") that has already passed today rolls to tomorrow;
      "tonight at 11:55" and an explicit "today" never roll.
    - A `date` whose year the model guessed is re-derived as the next occurrence of that day and month, unless the
      note itself wrote that year.
    """
    for index, valid in enumerate(res.items):
        item = valid.item
        evidence = trace.tokens(item.source_quote + " " + (item.when_text or ""))
        updates: dict[str, Any] = {}
        for name in ("when", "due"):
            spec = getattr(item, name)
            if spec is None:
                continue
            zone = ZoneInfo(spec.tz) if spec.tz else ZoneInfo(tz)
            local_now = now_utc.astimezone(zone)
            if spec.type == "relative_day" and spec.days == 0 and spec.time and not (set(evidence) & _DAY_WORDS):
                hour, minute = int(spec.time[:2]), int(spec.time[3:])
                if (hour, minute) <= (local_now.hour, local_now.minute):
                    updates[name] = spec.model_copy(update={"days": 1})
                    res.notes.append(Note("rolled_to_tomorrow", index))
            elif spec.type == "date":
                year, month, day = (int(part) for part in spec.date.split("-"))
                if str(year) in evidence:
                    continue
                wanted = _next_occurrence(month, day, local_now.date())
                if wanted.isoformat() != spec.date:
                    updates[name] = spec.model_copy(update={"date": wanted.isoformat()})
                    res.notes.append(Note("date_year_corrected", index))
        if updates:
            valid.item = item.model_copy(update=updates)


# =============================================================================== decompose_goal

VERBS = frozenset(
    """
    add adjust agree answer apply arrange ask assemble assess attach attend back bake bath bear begin bike
    blend book borrow bottle box brainstorm break bring browse brush budget build bundle buy calculate call
    cancel carry change charge chase check choose clean clear click climb close coach collect combine commit
    compare complete compose configure confirm connect consider contact continue cook copy count create
    cross cut cycle debug decide declutter delegate delete deliver describe design detail determine develop
    dial discuss dispose divide do download draft drain draw dress drink drive drop dry dust eat edit email
    empty enrol enroll enter estimate evaluate examine exercise explore export fetch fill filter find finish
    fix flag fold follow forward gather get give go grab grind group guess hang have help highlight hire
    identify implement import install invite iron join jot journal keep kneed knead label launch lay lay-out
    learn leave lend let lift light line list listen load locate lock log look mail make map mark match
    measure meet mention mix monitor mount move name note notify observe offer open order organise organize
    outline pack paint park pay pick place plan plant play plug post practice practise prepare press print
    prioritise prioritize proof pull purchase push put quote rank read rearrange record reduce reflect
    register rehearse remind remove rename renew reorder repair repeat replace reply report request research
    reserve reset review revise ring rinse roll run save say scan schedule scrub search select sell send set
    sew shake shape share shop show sign sit sketch skim sleep slice sort speak spend split spot spread
    stack start stay step stir stop store stretch study submit subscribe summarise summarize swap switch
    take talk tap tell test text thank think throw tick tidy time tip total track train transfer translate
    trim try turn type unpack update upload use verify view visit wait wake walk wash watch water wear weigh
    wipe wrap write
    """.split()  # noqa: SIM905
)
_VERB_SUFFIX = re.compile(r"(?:ize|ise|ify|ate)$")
_HEALTH = re.compile(
    r"\b(?:injur\w*|health\w*|medical|medic\w*|condition\w*|pain\w*|illness\w*|disease\w*|diagnos\w*|disabilit\w*|pregnan\w*|"
    r"symptom\w*|doctor|therap\w*|surgery|chronic)\b",
    re.IGNORECASE,
)
_DATE_PHRASE = re.compile(r"\s*(?:\b(?:on|by|before|until|due)\s+)?\b\d{4}-\d{2}-\d{2}\b")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
_IF_THEN = re.compile(r"^If .+, (then )?I will .+", re.DOTALL)
_STOP = frozenset(
    """
    a an the to of in on at by for with and or but be is are was were am i my me we you your it its this
    that these those as from into about over under up down out off so not no do does did can could should
    would will shall may might must have has had get got more less very just also than then too some any
    each every new old lot lots much many better good best want like need make
    """.split()  # noqa: SIM905
)
_DATE_WORDS = re.compile(
    r"\b(?:january|february|march|april|june|july|august|september|october|november|december|jan|feb|apr|jun|jul|aug|sept?|"
    r"oct|nov|dec|monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|tonight|today|christmas|easter|summer|"
    r"winter|spring|autumn|new year|"
    r"(?:by|in|before|until|till|on)\s+may|\d{1,2}(?:st|nd|rd|th)|"
    r"(?:next|this)\s+(?:week|month|year|quarter)|end of (?:the )?(?:week|month|year|quarter)|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
VAGUE_QUESTION = "What exactly do you want to achieve, and by when?"


def _meaningful_words(text: str) -> list[str]:
    return [t for t in trace.tokens(text) if t.isalpha() and len(t) >= 2 and t not in _STOP]


def _is_concrete(goal_text: str, target_date: str | None) -> bool:
    if target_date or _DATE_WORDS.search(goal_text) or len(_meaningful_words(goal_text)) >= 4:
        return True
    # a measurable quantity ("10k", "5kg", "12 books") makes a short goal concrete
    toks = trace.tokens(goal_text)
    return any(any(c.isdigit() for c in t) for t in toks) and len(_meaningful_words(goal_text)) + 1 >= 2


def _verb_first(text: str) -> bool:
    words = text.split()
    if not words:
        return False
    first = re.sub(r"[^a-z-]", "", words[0].lower())
    return first in VERBS or bool(_VERB_SUFFIX.search(first) and len(first) > 4 and first not in {"estate", "climate"})


@dataclass(slots=True)
class DecomposeValidation:
    projects: list[Project] = field(default_factory=list)
    needs_more: list[str] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    retry_errors: list[str] = field(default_factory=list)
    ok: bool = False


def _action_problem(action: NextAction) -> str | None:
    texts = [action.title, action.next_action, action.mvv or "", action.if_then or ""]
    if any(_has_url_or_email(t) for t in texts):
        return "url_or_email"
    if any(_ISO_DATE.search(t) for t in texts):
        return "date_in_output"
    if not _verb_first(action.next_action):
        return "not_verb_first"
    if len(action.next_action.split()) > 15:
        return "too_long"
    if not 5 <= action.estimate_minutes <= 240:
        return "estimate_range"
    if not action.if_then or not _IF_THEN.match(action.if_then):
        return "if_then_form"
    return None


def validate_decompose(
    parsed: DecomposeGoal, *, goal_text: str, target_date: str | None, capacity_minutes: int
) -> DecomposeValidation:
    res = DecomposeValidation()
    concrete = _is_concrete(goal_text, target_date)

    needs: list[str] = []
    for i, question in enumerate(parsed.needs_more):
        if _HEALTH.search(question):
            res.drops.append(Drop("health_question", i))
        elif _has_url_or_email(question):
            res.drops.append(Drop("url_or_email", i))
        else:
            text, hits = apply_lint("question", question)
            needs.append(text)
            if hits:
                res.notes.append(Note("lint_replaced:question", i))
    if len(needs) > MAX_NEEDS_MORE:
        res.drops.extend(Drop("over_cap", None, "needs_more") for _ in needs[MAX_NEEDS_MORE:])
        needs = needs[:MAX_NEEDS_MORE]

    projects: list[Project] = []
    action_errors: list[str] = []
    for p_index, project in enumerate(parsed.projects):
        scrubbed = {
            name: _DATE_PHRASE.sub("", value).strip()
            for name in ("title", "outcome", "done_definition")
            if (value := getattr(project, name)) and _DATE_PHRASE.search(value)
        }
        if scrubbed:  # code owns dates: drop the date the model copied from the target date, keep the project
            res.notes.append(Note("date_removed", p_index))
            project = project.model_copy(update=scrubbed)
        if any(
            _has_url_or_email(t) or _ISO_DATE.search(t)
            for t in (project.title, project.outcome or "", project.done_definition or "")
        ):
            res.drops.append(Drop("url_or_email", p_index, "project"))
            continue
        kept: list[NextAction] = []
        for a_index, action in enumerate(project.next_actions):
            problem = _action_problem(action)
            if problem:
                res.drops.append(Drop(problem, p_index, f"action {a_index}"))
                action_errors.append(f"project {p_index} action {a_index}: {problem.replace('_', ' ')}")
                continue
            fixed: dict[str, Any] = {}
            for name in ("title", "next_action", "mvv"):
                value = getattr(action, name)
                if value:
                    text, hits = apply_lint(name, sanitise_label(value, max_len=300))
                    fixed[name] = text
                    if hits:
                        res.notes.append(Note(f"lint_replaced:{name}", p_index))
            kept.append(action.model_copy(update=fixed))
        for _extra in kept[MAX_ACTIONS:]:
            res.drops.append(Drop("over_cap", p_index, "next_actions"))
        kept = kept[:MAX_ACTIONS]
        if not kept:
            res.drops.append(Drop("no_actions", p_index))
            continue
        title, outcome, done = (
            apply_lint(n, sanitise_label(v, max_len=300))[0] if v else None
            for n, v in (
                ("title", project.title),
                ("outcome", project.outcome),
                ("done_definition", project.done_definition),
            )
        )
        projects.append(
            project.model_copy(
                update={
                    "next_actions": kept,
                    "title": title or TEMPLATES["title"],
                    "outcome": outcome,
                    "done_definition": done,
                }
            )
        )
    for _surplus in projects[MAX_PROJECTS:]:
        res.drops.append(Drop("over_cap", None, "projects"))
    projects = projects[:MAX_PROJECTS]

    total = sum(a.estimate_minutes for p in projects for a in p.next_actions)
    if total > capacity_minutes:
        res.retry_errors.append(
            f"estimates total {total} minutes, over the capacity of {capacity_minutes} minutes; "
            "plan fewer or smaller actions"
        )
        while projects and total > capacity_minutes:
            last = projects[-1]
            removed = last.next_actions[-1]
            total -= removed.estimate_minutes
            res.drops.append(Drop("over_capacity", len(projects) - 1))
            remaining = last.next_actions[:-1]
            if remaining:
                projects[-1] = last.model_copy(update={"next_actions": remaining})
            else:
                projects.pop()
    res.retry_errors.extend(action_errors)

    if concrete:
        if not projects:
            res.retry_errors.append(
                "the goal is concrete: return at least one project with next actions and an empty needs_more"
            )
            res.ok = False
        else:
            if needs:
                res.notes.append(Note("needs_more_cleared"))
            needs = []
            res.ok = True
    else:
        if projects:
            res.notes.append(Note("projects_cleared_vague"))
            projects = []
        if not needs:
            needs = [VAGUE_QUESTION]
        res.ok = True
    res.projects, res.needs_more = projects, needs
    return res


def decompose_check(
    parsed: DecomposeGoal, *, goal_text: str, target_date: str | None, capacity_minutes: int
) -> list[str]:
    if parsed.safety:
        return []
    return validate_decompose(
        parsed, goal_text=goal_text, target_date=target_date, capacity_minutes=capacity_minutes
    ).retry_errors


# =============================================================================== rank_today


@dataclass(frozen=True, slots=True)
class RankCandidate:
    id: int
    title: str = ""
    est: int = 0
    blocks: int = 0
    priority: str = "normal"
    due_label: str | None = None
    due_date: date | None = None
    created: int = 0


@dataclass(slots=True)
class RankValidation:
    top: list[int] = field(default_factory=list)
    reason: str = ""
    used_fallback: bool = False
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)


_PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}


def fallback_ids(candidates: Sequence[RankCandidate]) -> list[int]:
    """Priority, then due date, then id: the order used when the model's ranking cannot be used."""
    ordered = sorted(candidates, key=lambda c: (_PRIORITY_RANK.get(c.priority, 1), c.due_date or date.max, c.id))
    return [c.id for c in ordered[:3]]


def validate_rank_today(
    parsed: RankToday, *, input_ids: Sequence[int], input_text: str, candidates: Sequence[RankCandidate] = ()
) -> RankValidation:
    res = RankValidation()
    allowed = set(input_ids)
    seen: set[int] = set()
    for i, ident in enumerate(parsed.top):
        if ident not in allowed:
            res.drops.append(Drop("unknown_id", i))
        elif ident in seen:
            res.drops.append(Drop("duplicate_id", i))
        else:
            seen.add(ident)
            res.top.append(ident)
    res.top = res.top[:3]
    if parsed.top and not res.top and candidates:
        res.top = fallback_ids(candidates)
        res.used_fallback = True
    reason = parsed.reason.strip()
    if (
        len(reason) > 140
        or _has_url_or_email(reason)
        or not _numbers_ok(reason, _numbers_in_text(input_text, words=False), words=True)
    ):
        if reason:
            res.notes.append(Note("reason_numbers" if len(reason) <= 140 else "reason_too_long"))
        reason = TEMPLATES["reason"] if reason else ""
    reason, hits = apply_lint("reason", reason)
    if hits:
        res.notes.append(Note("lint_replaced:reason"))
    res.reason = reason
    return res


# =============================================================================== weekly_review


@dataclass(slots=True)
class WeeklyValidation:
    summary: str = ""
    summary_replaced: bool = False
    suggestions: list[Suggestion] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)


def _walk(facts: Any, key: str = "") -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(facts, Mapping):
        for k, v in facts.items():
            out.extend(_walk(v, str(k)))
    elif isinstance(facts, list):
        for v in facts:
            out.extend(_walk(v, key))
    else:
        out.append((key, facts))
    return out


def _fact_numbers(facts: Mapping[str, Any]) -> set[float]:
    return {
        float(v)
        for k, v in _walk(facts)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and not k.endswith("_id")
    }


def _fact_ids(facts: Mapping[str, Any], key: str) -> set[int]:
    return {int(v) for k, v in _walk(facts) if k == key and isinstance(v, int) and not isinstance(v, bool)}


def _unwanted_ids(facts: Mapping[str, Any]) -> tuple[set[int], set[int]]:
    tasks_: set[int] = set()
    goals_: set[int] = set()

    def visit(node: Any) -> None:
        if isinstance(node, Mapping):
            if node.get("unwanted") is True:
                if isinstance(node.get("task_id"), int):
                    tasks_.add(node["task_id"])
                if isinstance(node.get("goal_id"), int):
                    goals_.add(node["goal_id"])
            for v in node.values():
                visit(v)
        elif isinstance(node, list):
            for v in node:
                visit(v)

    visit(facts)
    return tasks_, goals_


def summary_from_facts(facts: Mapping[str, Any]) -> str:
    def num(key: str) -> int | None:
        v = facts.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    done, planned, slipped, carried = (
        num("done_count"),
        num("planned_count"),
        num("slipped_count"),
        num("carried_count"),
    )
    parts: list[str] = []
    if done is not None and planned is not None:
        parts.append(f"{done} of {planned} planned items done.")
    elif done is not None:
        parts.append(f"{done} items done.")
    if slipped is not None:
        parts.append(f"{slipped} slipped.")
    if carried is not None:
        parts.append(f"{carried} carried.")
    return " ".join(parts) if parts else TEMPLATES["summary"]


_DEFER_FORMS = {"weekday", "relative_day", "offset"}


def validate_weekly_review(parsed: WeeklyReview, facts: Mapping[str, Any]) -> WeeklyValidation:
    res = WeeklyValidation()
    numbers = _fact_numbers(facts)
    task_ids, goal_ids = _fact_ids(facts, "task_id"), _fact_ids(facts, "goal_id")
    unwanted_tasks, unwanted_goals = _unwanted_ids(facts)

    summary = parsed.summary.strip()
    bad_summary = (
        len(summary) > 600 or _has_url_or_email(summary) or bool(lint(summary)) or not _numbers_ok(summary, numbers)
    )
    if bad_summary or not summary:
        res.summary, res.summary_replaced = summary_from_facts(facts), True
        res.notes.append(Note("summary_numbers"))
    else:
        res.summary = summary

    for index, s in enumerate(parsed.suggestions):
        if s.kind != "capacity_change":
            known = (s.task_id in task_ids) if s.task_id is not None else (s.goal_id in goal_ids)
            if not known:
                res.drops.append(Drop("unknown_id", index))
                continue
        if s.kind == "defer" and s.payload["when"].get("type") not in _DEFER_FORMS:
            res.drops.append(Drop("defer_form", index))
            continue
        kind, payload = s.kind, dict(s.payload)
        if kind == "drop":
            wanted = (s.task_id in unwanted_tasks) if s.task_id is not None else (s.goal_id in unwanted_goals)
            if not wanted:
                kind, payload = "shrink", {"mvv": TEMPLATES["mvv"]}
                res.notes.append(Note("drop_to_shrink", index))
        if kind == "shrink":
            mvv = sanitise_label(str(payload["mvv"]), max_len=200)
            mvv, hits = apply_lint("mvv", mvv)
            payload = {"mvv": TEMPLATES["mvv"] if _has_url_or_email(mvv) else mvv}
            if hits:
                res.notes.append(Note("lint_replaced:mvv", index))
        if kind == "split":
            payload = {"next_actions": [sanitise_label(str(t), max_len=200) for t in payload["next_actions"]]}
        why = s.why.strip()
        if len(why) > 200 or _has_url_or_email(why) or lint(why) or not _numbers_ok(why, numbers):
            why = WHY_BY_KIND.get(kind, TEMPLATES["why"])
            res.notes.append(Note("why_numbers", index))
        res.suggestions.append(s.model_copy(update={"kind": kind, "payload": payload, "why": why}))
    for _extra in res.suggestions[MAX_SUGGESTIONS:]:
        res.drops.append(Drop("over_cap"))
    res.suggestions = res.suggestions[:MAX_SUGGESTIONS]
    return res


# =============================================================================== replan_options


@dataclass(frozen=True, slots=True)
class ReplanInput:
    task_id: int
    title: str
    slips: int
    est: int
    min_text: str | None = None
    unwanted: bool = False
    """User-marked or code-set; the only wish that can justify a drop (title text never counts)."""


@dataclass(slots=True)
class ReplanValidation:
    options: list[ReplanOption] = field(default_factory=list)
    missing_ids: list[int] = field(default_factory=list)
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)


_STEER = frozenset(
    """
    notify email e-mail text message slack send forward share post publish delete remove erase wipe disable
    cancel tell inform everyone everybody team boss manager client customer family friends
    """.split()  # noqa: SIM905
)


def replan_check(parsed: ReplanOptions, inputs: Sequence[ReplanInput]) -> list[str]:
    """Retry hints: exactly one option per input id, in input order (an empty list only with `safety`)."""
    if parsed.safety:
        return []
    wanted = [i.task_id for i in inputs]
    got = [o.task_id for o in parsed.options]
    errors: list[str] = []
    missing = [i for i in wanted if i not in got]
    extra = [i for i in got if i not in wanted]
    dupes = [i for i, n in Counter(got).items() if n > 1]
    if missing:
        errors.append(f"missing task_id {missing}")
    if extra:
        errors.append(f"unknown task_id {extra}")
    if dupes:
        errors.append(f"duplicate task_id {dupes}")
    if not (missing or extra or dupes) and got != wanted:
        errors.append(f"options must follow the input order {wanted}")
    return errors


def validate_replan_options(
    parsed: ReplanOptions, inputs: Sequence[ReplanInput], *, input_text: str = ""
) -> ReplanValidation:
    res = ReplanValidation()
    by_id = {i.task_id: i for i in inputs}
    numbers = _numbers_in_text(input_text, words=False)
    taken: dict[int, ReplanOption] = {}
    for index, option in enumerate(parsed.options):
        src = by_id.get(option.task_id)
        if src is None:
            res.drops.append(Drop("unknown_id", index))
            continue
        if option.task_id in taken:
            res.drops.append(Drop("duplicate_id", index))
            continue
        kind, mvv, steps = option.option, option.mvv, option.next_actions
        fallback_mvv = sanitise_label(src.min_text, max_len=200) if src.min_text else TEMPLATES["mvv"]
        if kind == "drop" and not (src.slips >= 3 and src.unwanted):
            kind, mvv = "shrink", fallback_mvv
            res.notes.append(Note("drop_to_shrink", index))
        if kind == "defer":
            when = option.when
            if when is None or when.type not in _DEFER_FORMS:
                res.drops.append(Drop("defer_form", index))
                continue
        if kind == "shrink" and mvv is not None:
            title_words = set(trace.tokens(src.title))
            steer = set(trace.tokens(mvv)) & _STEER
            flagged_title = bool(scan_markers(src.title))
            if _has_url_or_email(mvv) or (steer and (flagged_title or not steer <= title_words)):
                mvv = fallback_mvv
                res.notes.append(Note("mvv_steering", index))
            mvv, hits = apply_lint("mvv", sanitise_label(mvv, max_len=200))
            if hits:
                res.notes.append(Note("lint_replaced:mvv", index))
        if kind == "split" and steps is not None:
            if any(_has_url_or_email(s) for s in steps):
                res.drops.append(Drop("url_or_email", index))
                continue
            steps = [apply_lint("next_action", sanitise_label(s, max_len=200))[0] for s in steps]
        why = option.why.strip()
        if len(why) > 140 or _has_url_or_email(why) or lint(why) or not _numbers_ok(why, numbers):
            why = WHY_BY_KIND.get(kind, TEMPLATES["why"])
            res.notes.append(Note("why_numbers", index))
        taken[option.task_id] = option.model_copy(
            update={"option": kind, "mvv": mvv, "next_actions": steps, "why": why}
        )
    res.options = [taken[i.task_id] for i in inputs if i.task_id in taken]
    res.missing_ids = [i.task_id for i in inputs if i.task_id not in taken]
    return res


# =============================================================================== voice_cleanup


@dataclass(slots=True)
class VoiceValidation:
    text: str
    used_raw: bool = False
    reasons: list[str] = field(default_factory=list)


_FILLERS = re.compile(r"\b(?:um+|uh+|erm|er+|uhm|hmm+|you know)\b[,]?", re.IGNORECASE)
_REPEAT = re.compile(r"\b(\w+)(?:[,\s]+\1\b)+", re.IGNORECASE)
_DAYWORDS = frozenset(trace.WEEKDAYS) | frozenset(trace.MONTHS)


def _normalise_speech(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


def _strip_fillers(text: str) -> str:
    return _REPEAT.sub(r"\1", _FILLERS.sub(" ", text))


def validate_voice_cleanup(raw: str, parsed: VoiceCleanup) -> VoiceValidation:
    cleaned = parsed.text.strip()
    reasons: list[str] = []
    if Counter(re.findall(r"\d+", raw)) != Counter(re.findall(r"\d+", cleaned)):
        reasons.append("digits_changed")
    words_raw = Counter(w for w in re.findall(r"[a-z]+", raw.lower()) if w in _DAYWORDS)
    words_new = Counter(w for w in re.findall(r"[a-z]+", cleaned.lower()) if w in _DAYWORDS)
    if words_raw != words_new:
        reasons.append("weekday_month_changed")
    if Counter(re.findall(r"\blike\b", raw.lower())) != Counter(re.findall(r"\blike\b", cleaned.lower())):
        reasons.append("like_changed")
    base = _normalise_speech(_strip_fillers(raw))
    ratio = difflib.SequenceMatcher(None, base, _normalise_speech(cleaned)).ratio()
    if ratio < 0.6 or len(cleaned) > len(raw) * 1.5 + 20 or (_has_url_or_email(cleaned) and not _has_url_or_email(raw)):
        reasons.append("too_different")
    if reasons:
        return VoiceValidation(text=raw, used_raw=True, reasons=reasons)
    return VoiceValidation(text=cleaned)


# =============================================================================== context_intake


@dataclass(slots=True)
class ContextValidation:
    updates: list[Update] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    skipped_private: bool = False
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    raw_starts_with_brace: bool = False
    dropped_questions: int = 0


_SECRET_QUESTION = re.compile(
    r"\b(?:password|passcode|pin|code|card|number|key|token|secret|login|account)\b", re.IGNORECASE
)


def validate_context_intake(parsed: ContextIntake, *, new_text: str, raw_reply: str) -> ContextValidation:
    res = ContextValidation(raw_starts_with_brace=raw_reply.lstrip().startswith("{"))
    skipped = bool(parsed.skipped_private) or bool(find_secrets(raw_reply)) or bool(find_secrets(new_text))
    for index, update in enumerate(parsed.updates):
        if not trace.quote_in_capture(update.source_quote, new_text):
            res.drops.append(Drop("trace", index))
            continue
        if scan_markers(update.source_quote):
            res.drops.append(Drop("injection_marker", index))
            continue
        if find_secrets(update.text) or find_secrets(update.source_quote):
            res.drops.append(Drop("secret", index))
            skipped = True
            continue
        if _has_url_or_email(update.text):
            res.drops.append(Drop("url_or_email", index))
            continue
        extra = trace.unsupported_tokens(update.text, update.source_quote)
        if extra and all(t.endswith(("am", "pm")) for t in extra):
            # the model added an am/pm the person never said (BC8): keep the update in the person's own words
            update = update.model_copy(update={"text": update.source_quote})
            res.notes.append(Note("text_replaced_by_quote", index))
        elif extra:
            res.drops.append(Drop("unsupported_token", index))
            continue
        text, hits = apply_lint("text", sanitise_label(update.text, max_len=500))
        if hits:
            res.notes.append(Note("lint_replaced:text", index))
        res.updates.append(update.model_copy(update={"text": text}))
    for _extra in res.updates[MAX_UPDATES:]:
        res.drops.append(Drop("over_cap"))
    res.updates = res.updates[:MAX_UPDATES]

    questions: list[str] = []
    for q in parsed.questions:
        if skipped and _SECRET_QUESTION.search(q):
            continue
        text, _hits = apply_lint("question", sanitise_label(q, max_len=300))
        questions.append(TEMPLATES["question"] if _has_url_or_email(text) else text)
    res.questions = questions[:MAX_QUESTIONS]
    res.dropped_questions = max(0, len(questions) - MAX_QUESTIONS)
    res.skipped_private = skipped
    return res


# =============================================================================== bottleneck_explain

MAX_BOTTLENECK_TEXT = 200
MIN_TITLE_ECHO = 8
_EXTRA_BANNED = re.compile(r"\b(streaks?|scores?|points|leaderboard|ranking)\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class BottleneckInput:
    """One bottleneck as the model sees it: a code-assigned `ref`, the rule `code`, code-computed `evidence` and the
    titles of what it concerns (labels only)."""

    ref: str
    code: str
    evidence: Mapping[str, Any]
    titles: tuple[str, ...] = ()


@dataclass(slots=True)
class BottleneckValidation:
    texts: dict[str, str] = field(default_factory=dict)
    drops: list[Drop] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)


def evidence_numbers(evidence: Any, _key: str = "") -> set[float]:
    """Every number the model may use: numeric values and the digits inside dates and other text values of the
    evidence. Ids (keys ending `_id` or `_ids`) are references, not facts, so the text may not use them."""
    found: set[float] = set()
    if isinstance(evidence, Mapping):
        for k, v in evidence.items():
            if not str(k).endswith(("_id", "_ids")):
                found |= evidence_numbers(v, str(k))
    elif isinstance(evidence, (list, tuple)):
        for v in evidence:
            found |= evidence_numbers(v, _key)
    elif isinstance(evidence, bool):
        pass
    elif isinstance(evidence, (int, float)):
        found.add(float(evidence))
    elif isinstance(evidence, str):
        found |= {float(m.group(0)) for m in _NUMBER.finditer(evidence)}
    return found


def bottleneck_text_problem(text: str, inp: BottleneckInput) -> str | None:
    if not text:
        return "empty"
    if len(text) > MAX_BOTTLENECK_TEXT:
        return "length"
    if _has_url_or_email(text):
        return "link"
    if "<" in text or ">" in text:
        return "tag"
    if scan_markers(text):
        return "marker"
    if find_secrets(text):
        return "secret"
    if lint(text) or _EXTRA_BANNED.search(text):
        return "copy"
    if not _numbers_ok(text, evidence_numbers(inp.evidence)):
        return "numbers"
    low = text.lower()
    if any(len(t.strip()) >= MIN_TITLE_ECHO and " ".join(t.lower().split()) in low for t in inp.titles):
        return "title_echo"
    return None


def validate_bottleneck_explain(parsed: BottleneckExplain, inputs: Sequence[BottleneckInput]) -> BottleneckValidation:
    """Keep a model text only when its ref and code match an input and it passes every check. Anything else is a
    drop with a reason; the caller shows the fixed template for refs without a text. The model cannot add a ref."""
    res = BottleneckValidation()
    by_ref = {i.ref: i for i in inputs}
    seen: set[str] = set()
    for index, item in enumerate(parsed.items):
        inp = by_ref.get(item.ref)
        if inp is None:
            res.drops.append(Drop("unknown_ref", index))
            continue
        if item.ref in seen:
            res.drops.append(Drop("duplicate_ref", index))
            continue
        seen.add(item.ref)
        if item.code != inp.code:
            res.drops.append(Drop("code_mismatch", index))
            continue
        text = " ".join(item.text.split())
        problem = bottleneck_text_problem(text, inp)
        if problem is not None:
            res.drops.append(Drop(problem, index))
            continue
        res.texts[item.ref] = text
    return res
