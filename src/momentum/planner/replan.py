"""End-of-day sweep, the morning slipped menu and the daily plan (PLAN T5 and T7).

Code computes every number. Blocks are NEVER moved: the sweep only changes a past committed task
block's status to `slipped` and records a `task_events` row. Moving anything needs an accepted proposal.

ADDENDUM-2 #10 is enforced in `gate_option`: `drop` is offered and accepted only when the task has
slipped on >= 3 distinct days AND the user marked it unwanted (settings key `unwanted_task_ids`,
written by code through `mark_unwanted`); otherwise a `drop` becomes `shrink`.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.interfaces import AvailabilityWindow, FixedBlock, PlannedBlock, PlanTask
from momentum.planner import capacity, preferences
from momentum.planner.conflicts import needed_minutes
from momentum.planner.placement import availability_from_rows, fixed_blocks_from_rows, place
from momentum.timeutil.zones import local_to_utc, utc_to_local

__all__ = [
    "DROP_MIN_SLIPS",
    "FALLBACK_OPTIONS",
    "OPTIONS",
    "UNWANTED_KEY",
    "DailyItem",
    "DailyPlan",
    "MenuOption",
    "PlanContext",
    "SlippedBlock",
    "SlippedItem",
    "context_from_conn",
    "daily_plan",
    "drop_allowed",
    "gate_option",
    "is_unwanted",
    "mark_unwanted",
    "slip_count",
    "slipped_menu",
    "sweep_slipped",
]

OPTIONS = ("carry", "shrink", "defer", "split", "drop")
FALLBACK_OPTIONS = ("carry", "shrink", "defer")
DROP_MIN_SLIPS = 3
UNWANTED_KEY = "unwanted_task_ids"
DEFAULT_ESTIMATE_MIN = 30
PREFERENCES_KEY = "planning_preferences"
"""Settings key of the accepted planning preferences (P13); `services.context` owns writing it."""
DEFER_DAYS = 2
RESOLVING_EVENTS = frozenset({"carried", "rescheduled", "shrunk", "deferred", "dropped", "done"})


@dataclass(frozen=True, slots=True)
class PlanContext:
    """Everything placement needs besides tasks and blocks (all injected, no clock reads)."""

    now: datetime
    tz: str
    availability: tuple[AvailabilityWindow, ...]
    cap: int = 300
    buffer: float = 1.3
    overrides: tuple[capacity.CapacityOverride, ...] = ()
    quiet: tuple[str, str] | None = (Settings().quiet_start, Settings().quiet_end)
    horizon_days: int = 7


def context_from_conn(
    conn: sqlite3.Connection, now: datetime, tz: str, settings: Settings | None = None
) -> PlanContext:
    held = settings or Settings()
    return PlanContext(
        now=now,
        tz=tz,
        availability=preferences.apply(
            availability_from_rows(repo.list_availability(conn)), repo.get_setting(conn, PREFERENCES_KEY, {})
        ),
        cap=held.load_cap_min,
        buffer=capacity.buffer_from_conn(conn, held.buffer_default),
        overrides=tuple(capacity.load_overrides(conn)),
        quiet=(held.quiet_start, held.quiet_end),
    )


# --------------------------------------------------------------------------- the drop gate


def drop_allowed(slips: int, unwanted: bool) -> bool:
    return slips >= DROP_MIN_SLIPS and unwanted


def gate_option(option: str, *, slips: int, unwanted: bool) -> tuple[str, bool]:
    """Return (option to use, converted). A `drop` that is not allowed becomes `shrink`."""
    if option not in OPTIONS:
        raise ValueError(f"unknown replan option: {option!r}")
    if option == "drop" and not drop_allowed(slips, unwanted):
        return "shrink", True
    return option, False


def mark_unwanted(conn: sqlite3.Connection, task_id: int, now_utc: int) -> None:
    """Record that the user no longer wants this task (code-set; the caller owns the transaction)."""
    ids = {int(i) for i in repo.get_setting(conn, UNWANTED_KEY, [])}
    ids.add(task_id)
    repo.set_setting(conn, UNWANTED_KEY, sorted(ids), now_utc)


def is_unwanted(conn: sqlite3.Connection, task_id: int) -> bool:
    return task_id in {int(i) for i in repo.get_setting(conn, UNWANTED_KEY, [])}


# --------------------------------------------------------------------------- end-of-day sweep


@dataclass(frozen=True, slots=True)
class SlippedBlock:
    block_id: int
    task_id: int | None
    title: str
    start_utc: datetime
    end_utc: datetime


def sweep_slipped(conn: sqlite3.Connection, now_utc: datetime, tz: str) -> list[SlippedBlock]:
    """Mark past committed task blocks that are not done as `slipped`. Never moves or deletes a block.

    Only `kind='task'` blocks can slip (a class or a break that passed was simply attended or not).
    A block whose task is no longer active is left alone. Each slip writes a `slipped` task event
    (actor system) with the block id and its local date. The caller owns the transaction.
    """
    now_s = int(now_utc.timestamp())
    swept: list[SlippedBlock] = []
    for row in repo.list_time_blocks(conn, status="committed", kind="task"):
        if row["end_utc"] > now_s:
            continue
        task_id = row["task_id"]
        if task_id is not None:
            task = repo.get_task(conn, task_id)
            if task is None or task["status"] != "active":
                continue
        if not repo.mark_block_slipped(conn, row["id"], now_s):
            continue
        start = datetime.fromtimestamp(row["start_utc"], UTC)
        if task_id is not None:
            repo.add_task_event(
                conn,
                task_id,
                "slipped",
                "system",
                now_s,
                {"block_id": row["id"], "date": utc_to_local(start, tz).date().isoformat()},
            )
        swept.append(SlippedBlock(row["id"], task_id, row["title"], start, datetime.fromtimestamp(row["end_utc"], UTC)))
    return swept


def slip_count(conn: sqlite3.Connection, task_id: int) -> int:
    """Distinct local days on which the task slipped (several blocks on one day count once)."""
    seen: set[str] = set()
    for event in repo.list_task_events(conn, task_id=task_id, event="slipped"):
        detail = json.loads(event["detail_json"]) if event["detail_json"] else {}
        seen.add(str(detail.get("date", f"event-{event['id']}")))
    return len(seen)


# --------------------------------------------------------------------------- morning menu


@dataclass(frozen=True, slots=True)
class MenuOption:
    option: str
    feasible: bool
    reason: str | None = None
    """Why it is not feasible (from placement), or None."""
    adds: tuple[PlannedBlock, ...] = ()
    """Blocks placement would add if this option is accepted (proposal only; nothing is written)."""


@dataclass(frozen=True, slots=True)
class SlippedItem:
    task_id: int
    title: str
    slips: int
    unwanted: bool
    allowed: tuple[str, ...]
    """Options code will accept; `drop` appears only when `drop_allowed`."""
    options: tuple[MenuOption, ...]
    suggested: str | None
    """The (gated) model choice, or None when the fallback menu is used."""
    converted_from: str | None
    source: str
    """'llm' or 'fallback'."""


def _committed_load(rows: Sequence[Any], tz: str) -> dict[date, int]:
    load: dict[date, int] = {}
    for row in rows:
        if row["kind"] != "task" or row["status"] != "committed":
            continue
        day = utc_to_local(datetime.fromtimestamp(row["start_utc"], UTC), tz).date()
        load[day] = load.get(day, 0) + (row["end_utc"] - row["start_utc"]) // 60
    return load


def _plan_task(row: Any, estimate: int | None = None, task_id: int | None = None) -> PlanTask:
    return PlanTask(
        id=row["id"] if task_id is None else task_id,
        title=row["title"],
        estimate_min=estimate if estimate is not None else (row["estimate_min"] or DEFAULT_ESTIMATE_MIN),
        energy=row["energy"],
        priority=row["priority"],
        due_date=date.fromisoformat(row["due_date"]) if row["due_date"] else None,
        created_utc=row["created_utc"],
    )


def _shrunk(estimate: int) -> int:
    return max(5, (estimate // 2) // 5 * 5)


def _evaluate(option: str, row: Any, ctx: PlanContext, fixed: list[FixedBlock], load: dict[date, int]) -> MenuOption:
    if option == "drop":
        return MenuOption("drop", True)
    estimate = row["estimate_min"] or DEFAULT_ESTIMATE_MIN
    now = ctx.now
    tasks: list[PlanTask]
    if option == "carry":
        tasks = [_plan_task(row)]
    elif option == "shrink":
        tasks = [_plan_task(row, _shrunk(estimate))]
    elif option == "defer":
        day = utc_to_local(ctx.now, ctx.tz).date() + timedelta(days=DEFER_DAYS)
        now = local_to_utc(datetime.combine(day, time(0, 0)), ctx.tz).utc
        tasks = [_plan_task(row)]
    else:  # split: two halves, the second waits for the first
        half = max(5, math.ceil(estimate / 2))
        first = _plan_task(row, half, -(row["id"] * 2 + 1))
        second = _plan_task(row, half, -(row["id"] * 2 + 2))
        tasks = [first, replace(second, depends_on=(first.id,))]
    proposal = place(
        tasks,
        fixed,
        ctx.availability,
        ctx.cap,
        ctx.buffer,
        ctx.horizon_days,
        now=now,
        tz=ctx.tz,
        overrides=ctx.overrides,
        committed_load=load,
        quiet=ctx.quiet,
    )
    if proposal.unplaced:
        return MenuOption(option, False, "; ".join(u.reason for u in proposal.unplaced))
    adds = tuple(PlannedBlock(row["id"], b.start_utc, b.end_utc, b.tz) for b in proposal.adds)
    return MenuOption(option, True, None, adds)


def _pending_slipped_task_ids(conn: sqlite3.Connection, now_s: int) -> list[int]:
    """Active tasks with a slipped block that nothing has resolved yet (no later carry/shrink/defer/drop,
    and no committed block still ahead)."""
    candidates = sorted({r["task_id"] for r in repo.list_time_blocks(conn, status="slipped") if r["task_id"]})
    future = {r["task_id"] for r in repo.list_time_blocks(conn, status="committed") if r["start_utc"] > now_s}
    pending: list[int] = []
    for task_id in candidates:
        task = repo.get_task(conn, task_id)
        if task is None or task["status"] != "active" or task_id in future:
            continue
        events = repo.list_task_events(conn, task_id=task_id)
        last_slip = max((e["id"] for e in events if e["event"] == "slipped"), default=None)
        if last_slip is None:
            continue
        if any(e["id"] > last_slip and e["event"] in RESOLVING_EVENTS for e in events):
            continue
        pending.append(task_id)
    return pending


def slipped_menu(
    conn: sqlite3.Connection,
    ctx: PlanContext,
    llm_choices: Mapping[int, str] | None = None,
) -> list[SlippedItem]:
    """The morning list of slipped items with checked options.

    `llm_choices` maps task id to the option the model picked; unknown ids and unusable choices are
    ignored. Without a choice an item gets the deterministic menu carry / shrink / defer. Every shown
    option is run through `place()`; `drop` follows the gate in `gate_option`.
    """
    now_s = int(ctx.now.timestamp())
    block_rows = repo.list_time_blocks(conn, status="committed")
    fixed = fixed_blocks_from_rows(block_rows)
    load = _committed_load(block_rows, ctx.tz)
    items: list[SlippedItem] = []
    for task_id in _pending_slipped_task_ids(conn, now_s):
        row = repo.get_task(conn, task_id)
        if row is None:  # pragma: no cover - checked by _pending_slipped_task_ids
            continue
        slips = slip_count(conn, task_id)
        unwanted = is_unwanted(conn, task_id)
        allowed = ("carry", "shrink", "defer", "split") + (("drop",) if drop_allowed(slips, unwanted) else ())
        suggested: str | None = None
        converted: str | None = None
        choice = (llm_choices or {}).get(task_id)
        if choice in OPTIONS:
            suggested, was_converted = gate_option(choice, slips=slips, unwanted=unwanted)
            converted = choice if was_converted else None
        shown = list(FALLBACK_OPTIONS)
        if suggested is not None and suggested not in shown:
            shown.append(suggested)
        items.append(
            SlippedItem(
                task_id=task_id,
                title=row["title"],
                slips=slips,
                unwanted=unwanted,
                allowed=allowed,
                options=tuple(_evaluate(o, row, ctx, fixed, load) for o in shown),
                suggested=suggested,
                converted_from=converted,
                source="llm" if suggested is not None else "fallback",
            )
        )
    return items


# --------------------------------------------------------------------------- daily plan


@dataclass(frozen=True, slots=True)
class DailyItem:
    kind: str
    """'block', 'carried', 'due_today', 'due_earlier' or 'due_tomorrow'."""
    title: str
    task_id: int | None = None
    block_id: int | None = None
    start_utc: datetime | None = None
    minutes: int = 0
    due_date: date | None = None


@dataclass(frozen=True, slots=True)
class DailyPlan:
    date: date
    items: tuple[DailyItem, ...]
    """At most `max_items`, most relevant first."""
    total_candidates: int
    hidden_count: int
    cap_min: int
    committed_min: int
    unscheduled_min: int
    load_min: int
    remaining_min: int
    over_cap_by: int


_GROUP_RANK = {"block": 0, "carried": 1, "due_today": 2, "due_earlier": 3, "due_tomorrow": 4}


def daily_plan(conn: sqlite3.Connection, ctx: PlanContext, max_items: int = 5) -> DailyPlan:
    """Today's view: committed blocks, carried items and items due today or tomorrow, with load vs cap.

    Items due earlier than today are included as `due_earlier` (so a return after a long absence is not
    lost) but only `max_items` are shown; the rest is counted in `hidden_count`. All numbers come from code.
    """
    today = utc_to_local(ctx.now, ctx.tz).date()
    tomorrow = today + timedelta(days=1)
    cap_min = math.floor(capacity.daily_capacity(today, ctx.cap, ctx.overrides) + 1e-9)
    candidates: list[tuple[tuple[int, int, str, int], DailyItem]] = []
    blocked_tasks: set[int] = set()
    committed_min = 0
    for row in repo.list_time_blocks(conn, status="committed"):
        start = datetime.fromtimestamp(row["start_utc"], UTC)
        if utc_to_local(start, ctx.tz).date() != today:
            continue
        minutes = (row["end_utc"] - row["start_utc"]) // 60
        if row["kind"] == "task":
            committed_min += minutes
        if row["task_id"] is not None:
            blocked_tasks.add(row["task_id"])
        candidates.append(
            (
                (0, row["start_utc"], "", row["id"]),
                DailyItem("block", row["title"], row["task_id"], row["id"], start, minutes),
            )
        )
    carried_ids = _carried_task_ids(conn)
    unscheduled = 0
    for task in repo.list_tasks(conn, status="active"):
        tid = task["id"]
        if tid in blocked_tasks:
            continue
        due = date.fromisoformat(task["due_date"]) if task["due_date"] else None
        if tid in carried_ids:
            kind = "carried"
        elif due is None or due > tomorrow:
            continue
        elif due == today:
            kind = "due_today"
        elif due < today:
            kind = "due_earlier"
        else:
            kind = "due_tomorrow"
        need = needed_minutes(task["estimate_min"] or DEFAULT_ESTIMATE_MIN, ctx.buffer)
        unscheduled += need
        candidates.append(
            (
                (_GROUP_RANK[kind], task["priority"], (due or date.max).isoformat(), tid),
                DailyItem(kind, task["title"], tid, None, None, need, due),
            )
        )
    candidates.sort(key=lambda pair: (pair[0][0], pair[0][1], pair[0][2], pair[0][3]))
    shown = tuple(item for _, item in candidates[:max_items])
    load = committed_min + unscheduled
    return DailyPlan(
        date=today,
        items=shown,
        total_candidates=len(candidates),
        hidden_count=len(candidates) - len(shown),
        cap_min=cap_min,
        committed_min=committed_min,
        unscheduled_min=unscheduled,
        load_min=load,
        remaining_min=max(cap_min - load, 0),
        over_cap_by=max(load - cap_min, 0),
    )


def _carried_task_ids(conn: sqlite3.Connection) -> set[int]:
    """Tasks whose most recent event is `carried`."""
    latest: dict[int, tuple[int, str]] = {}
    for event in repo.list_rows(conn, "task_events"):
        latest[event["task_id"]] = (event["id"], event["event"])
    return {tid for tid, (_, name) in latest.items() if name == "carried"}
