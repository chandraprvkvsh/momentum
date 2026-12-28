"""Proactive adjustments (ADDENDUM-3 D6, phase P12): at most one small bundle of suggestions a day.

When the plan gets too tight, code prepares up to three PROPOSALS (a defer, a shrink) so the person can accept them in
one action instead of replanning by hand. Nothing is ever applied here: this module writes proposals (origin
`adjustment`, status `proposed`) and flips its own unanswered ones to `expired`. No committed row changes without an
accept, and no model is involved: the bottleneck detector and the focus score decide, fixed templates word it.

Guards (each has a named constant and tests at its edges):

- one bundle per LOCAL day (the person's zone, so a 23 or 25 hour DST day is still one day);
- no new bundle while an earlier one is still open (not decided and under 24 hours old);
- at most `BUNDLE_MAX` (3) proposals, ranked by the detector's severity;
- an unanswered proposal expires after 24 hours (`EXPIRY_S`);
- the same subject (the detector's key) is left alone for 72 hours (`COOLDOWN_S`), even after a reject;
- nothing is made in quiet hours, and the mode `off` makes nothing at all;
- a recent crisis-held capture (`HOLD_WINDOW_S`) is reported so the daemon sends no desktop notice (the in-app card is
  passive and stays).

The daemon calls `create_bundle` and `expire_stale`; the web process shows `open_bundle` on Today.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.llm.copy_rules import TEMPLATES
from momentum.llm.injection import sanitise_label
from momentum.planner import replan
from momentum.planner.bottlenecks import Snapshot
from momentum.planner.conflicts import needed_minutes
from momentum.services import bottlenecks as sb
from momentum.services import capture, context, plan, proposals
from momentum.timeutil.quiet import in_quiet_hours_at
from momentum.timeutil.zones import utc_to_local

__all__ = [
    "BUNDLE_MAX",
    "COOLDOWN_S",
    "DAILY_PLAN_KEY",
    "DEFAULT_MODE",
    "ELIGIBLE",
    "EXPIRY_S",
    "HOLD_WINDOW_S",
    "MODES",
    "MODE_KEY",
    "ORIGIN",
    "BundleResult",
    "DailyPlanFacts",
    "PastDateFacts",
    "cooled_subjects",
    "create_bundle",
    "crisis_hold_active",
    "daily_plan_facts",
    "expire_stale",
    "get_daily_plan_notify",
    "get_mode",
    "open_bundle",
    "set_daily_plan_notify",
    "set_mode",
]

ORIGIN = "adjustment"
MODES = ("off", "in_app", "notify")
"""`off`: no bundles. `in_app`: a card on Today, nothing sent. `notify`: the card plus one desktop notification."""
DEFAULT_MODE = "in_app"
MODE_KEY = "proactive_mode"
DAILY_PLAN_KEY = "daily_plan_notify"
BUNDLE_MAX = 3
EXPIRY_S = 24 * 3600
COOLDOWN_S = 72 * 3600
HOLD_WINDOW_S = 72 * 3600
"""How long after a crisis-held capture the daemon stays silent (an assumption: three days, UNVERIFIED as best)."""
ELIGIBLE = ("deadline_risk", "overloaded_days")
"""The detector codes that can start a bundle (ADDENDUM-3 D6 triggers 2 and 3). Both come from `planner.bottlenecks`."""
_DAY_SLACK_S = 3 * 24 * 3600
"""Look-back used to find 'today' without scanning every proposal (larger than any zone offset)."""


@dataclass(frozen=True, slots=True)
class BundleResult:
    status: str
    """`created`, or why not: `off`, `quiet`, `already_today`, `open_bundle`, `nothing`."""
    batch_id: str | None = None
    proposal_ids: tuple[int, ...] = ()
    skipped: tuple[str, ...] = ()
    """Detector keys that were left out (cooled down, or the target already has an open proposal)."""
    skipped_subjects: tuple[str, ...] = ()
    """The part of `skipped` that was left out because of the 72 hour cool-down."""


@dataclass(frozen=True, slots=True)
class DailyPlanFacts:
    count: int
    load_min: int
    cap_min: int
    titles: tuple[str, ...]
    """The person's own titles with angle brackets removed; at most three are shown."""


@dataclass(frozen=True, slots=True)
class _Planned:
    kind: str
    target_id: int
    payload: dict[str, Any]


# --------------------------------------------------------------------------- the person's choices


def get_mode(db: sqlite3.Connection) -> str:
    value = repo.get_setting(db, MODE_KEY, DEFAULT_MODE)
    return value if isinstance(value, str) and value in MODES else DEFAULT_MODE


def set_mode(db: sqlite3.Connection, mode: str, *, now: datetime) -> None:
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError("Choose off, in the app only, or a desktop notification.")
    with write_tx(db):
        repo.set_setting(db, MODE_KEY, mode, int(now.timestamp()))


def get_daily_plan_notify(db: sqlite3.Connection) -> bool:
    return repo.get_setting(db, DAILY_PLAN_KEY, False) is True


def set_daily_plan_notify(db: sqlite3.Connection, enabled: bool, *, now: datetime) -> None:
    if not isinstance(enabled, bool):
        raise ValueError("The daily plan notification is on or off.")
    with write_tx(db):
        repo.set_setting(db, DAILY_PLAN_KEY, enabled, int(now.timestamp()))


# --------------------------------------------------------------------------- reading the guards


def _local_day(now: datetime, tz: str) -> str:
    return utc_to_local(now, tz).date().isoformat()


def _created_on_local_day(db: sqlite3.Connection, now: datetime, tz: str) -> bool:
    today = _local_day(now, tz)
    rows = db.execute(
        "SELECT created_utc FROM proposals WHERE origin=? AND created_utc>?",
        (ORIGIN, int(now.timestamp()) - _DAY_SLACK_S),
    ).fetchall()
    return any(_local_day(datetime.fromtimestamp(r["created_utc"], UTC), tz) == today for r in rows)


def _open_rows(db: sqlite3.Connection, now_s: int) -> list[sqlite3.Row]:
    return list(
        db.execute(
            "SELECT * FROM proposals WHERE origin=? AND status='proposed' AND created_utc>? ORDER BY id",
            (ORIGIN, now_s - EXPIRY_S),
        ).fetchall()
    )


def cooled_subjects(db: sqlite3.Connection, *, now: datetime) -> set[str]:
    """Detector keys that had an adjustment in the last 72 hours, whatever happened to it afterwards."""
    cutoff = int(now.timestamp()) - COOLDOWN_S
    subjects: set[str] = set()
    for row in db.execute("SELECT payload_json FROM proposals WHERE origin=? AND created_utc>?", (ORIGIN, cutoff)):
        try:
            subject = json.loads(row["payload_json"]).get("subject")
        except (ValueError, AttributeError):
            continue
        if isinstance(subject, str):
            subjects.add(subject)
    return subjects


def open_bundle(db: sqlite3.Connection, *, now: datetime) -> list[proposals.Proposal]:
    """The proposals of the open bundle (open and under 24 hours old). Reads only; right even before the daemon runs."""
    rows = _open_rows(db, int(now.timestamp()))
    if not rows:
        return []
    newest = rows[-1]["batch_id"]
    found = [proposals.get_proposal(db, r["id"]) for r in rows if r["batch_id"] == newest]
    return [p for p in found if p is not None]


def expire_stale(db: sqlite3.Connection, *, now: datetime) -> int:
    """Unanswered adjustment proposals older than 24 hours become `expired`. Decided ones are never touched."""
    now_s = int(now.timestamp())
    cutoff = now_s - EXPIRY_S
    if not repo.has_stale_open_proposals(db, ORIGIN, cutoff):
        return 0
    with write_tx(db):
        return repo.expire_stale_proposals(db, ORIGIN, cutoff, now_s)


def crisis_hold_active(db: sqlite3.Connection, *, now: datetime) -> bool:
    """True when a capture was held for safety in the last 72 hours (the capture service stores `safety_hold`)."""
    row = db.execute(
        "SELECT 1 FROM captures WHERE error='safety_hold' AND created_utc>? LIMIT 1",
        (int(now.timestamp()) - HOLD_WINDOW_S,),
    ).fetchone()
    return row is not None


# --------------------------------------------------------------------------- building the bundle


def _open_for(db: sqlite3.Connection, kind: str, target_id: int) -> bool:
    return any(p.target_id == target_id for p in proposals.list_proposals(db, status="proposed", kind=kind))


def _plan_one(
    db: sqlite3.Connection, view: sb.BottleneckView, *, now: datetime, tz: str, settings: Settings, snap: Snapshot
) -> _Planned | None:
    """The one proposal for one bottleneck, or None when there is nothing sensible to propose."""
    base: dict[str, Any] = {"questions": [], "why": view.summary, "subject": view.key, "code": view.code}
    try:
        if view.code == "overloaded_days":
            target = sb._lowest_focus(db, now, tz, settings, snap, view)
            row = repo.get_task(db, target)
            if row is None or row["status"] != "active":
                return None
            need = needed_minutes(int(row["estimate_min"] or replan.DEFAULT_ESTIMATE_MIN), snap.buffer)
            day = snap.today + timedelta(days=sb._room_days(snap, need))
            res = capture.resolve_spec(
                capture.domain_when({"type": "date", "date": day.isoformat()}), now, tz, context.get_prefs(db)
            )
            if res is None or res.resolved is None:
                return None
            payload = {
                **base,
                "task_id": target,
                "title": row["title"],
                "slips": replan.slip_count(db, target),
                **capture.time_fields(res),
            }
            return _Planned("defer", target, payload)
        ids = sb._goal_task_ids(db, view.subject_ids[0]) if view.subject == "goal" else list(view.subject_ids)
        target = sb._largest(db, ids)
        row = repo.get_task(db, target)
        if row is None:
            return None
        payload = {
            **base,
            "task_id": target,
            "title": row["title"],
            "slips": replan.slip_count(db, target),
            "mvv": sanitise_label(TEMPLATES["mvv"], max_len=200),
        }
        return _Planned("shrink", target, payload)
    except ValueError:  # nothing open to change, or nothing holds time on those days
        return None


def create_bundle(db: sqlite3.Connection, *, now: datetime, tz: str, settings: Settings | None = None) -> BundleResult:
    """Make today's bundle if there is one to make. Idempotent: a second call the same local day creates nothing.

    The proposals are written in ONE transaction, after the guards are checked again under the write lock, so two
    callers can never leave two bundles and a crash can never leave half of one. Nothing else is written.
    """
    if get_mode(db) == "off":
        return BundleResult("off")
    held = settings or context.get_settings(db)
    if in_quiet_hours_at(now, tz, held.quiet_start, held.quiet_end):
        return BundleResult("quiet")
    if _created_on_local_day(db, now, tz):
        return BundleResult("already_today")
    if _open_rows(db, int(now.timestamp())):
        return BundleResult("open_bundle")
    views, snap = sb._detect_full(db, now, tz, held)
    cooled = cooled_subjects(db, now=now)
    planned: list[_Planned] = []
    skipped: list[str] = []
    skipped_subjects: list[str] = []
    for view in views:
        if view.code not in ELIGIBLE:
            continue
        if view.key in cooled:
            skipped.append(view.key)
            skipped_subjects.append(view.key)
            continue
        one = _plan_one(db, view, now=now, tz=tz, settings=held, snap=snap)
        if one is None or _open_for(db, one.kind, one.target_id) or any(p.target_id == one.target_id for p in planned):
            skipped.append(view.key)
            continue
        planned.append(one)
        if len(planned) == BUNDLE_MAX:
            break
    if not planned:
        return BundleResult("nothing", skipped=tuple(skipped), skipped_subjects=tuple(skipped_subjects))
    now_s = int(now.timestamp())
    with write_tx(db):
        if _created_on_local_day(db, now, tz) or _open_rows(db, now_s):  # another process got here first
            return BundleResult("already_today")
        batch = proposals.new_batch_id()
        ids = tuple(
            proposals.create_proposal(
                db, now_s, batch_id=batch, origin=ORIGIN, kind=p.kind, payload=p.payload, target_id=p.target_id
            )
            for p in planned
        )
    return BundleResult("created", batch, ids, tuple(skipped), tuple(skipped_subjects))


# --------------------------------------------------------------------------- the daily plan notice


def daily_plan_facts(
    db: sqlite3.Connection, *, now: datetime, tz: str, settings: Settings | None = None
) -> DailyPlanFacts | None:
    """Counts and titles for the optional morning notification, or None when nothing is planned (nothing to send)."""
    view = plan.today_view(db, now=now, tz=tz, settings=settings or context.get_settings(db), llm=None)
    daily = view.plan
    if not daily.items:
        return None
    titles = tuple(t for t in (sanitise_label(i.title, max_len=200) for i in daily.items) if t)
    return DailyPlanFacts(daily.total_candidates, daily.load_min, daily.cap_min, titles)


# --------------------------------------------------------------------------- past-date and weekly-review nudges


@dataclass(frozen=True, slots=True)
class PastDateFacts:
    count: int
    titles: tuple[str, ...]
    """The person's own titles with angle brackets removed; at most three are shown."""


def past_date_facts(db: sqlite3.Connection, *, now: datetime, tz: str) -> PastDateFacts | None:
    """Open tasks whose due date is before the local day, or None. Read-only: a past date is never moved forward."""
    today = _local_day(now, tz)
    rows = db.execute(
        "SELECT title FROM tasks WHERE status='active' AND due_date IS NOT NULL AND due_date<? "
        "ORDER BY due_date, priority, id",
        (today,),
    ).fetchall()
    if not rows:
        return None
    titles = tuple(t for t in (sanitise_label(r["title"], max_len=200) for r in rows[:3]) if t)
    return PastDateFacts(len(rows), titles)


def weekly_review_week(db: sqlite3.Connection, *, now: datetime, tz: str) -> str | None:
    """The Monday (YYYY-MM-DD) of the week to review when the weekly-review notice is due, else None.

    Due on the local Sunday, when that week has not been opened yet and there is something to look back on
    (an open task, or one finished in the last 7 days).
    """
    local = utc_to_local(now, tz).date()
    if local.weekday() != 6:
        return None
    monday = (local - timedelta(days=6)).isoformat()
    if repo.list_reviews(db, type="weekly", period_start=monday):
        return None
    since = int(now.timestamp()) - 7 * 24 * 3600
    has_work = db.execute(
        "SELECT 1 FROM tasks WHERE status='active' OR (status='done' AND completed_utc>=?) LIMIT 1", (since,)
    ).fetchone()
    return monday if has_work else None
