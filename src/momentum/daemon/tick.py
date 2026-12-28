"""One daemon tick (PLAN section 5.2). Pure of clocks and desktops: both are injected.

Per tick: resume detection, system-zone check, stale-claim recovery, materialise the next instances,
select due pending instances, apply the policy, claim, send and record, then the heartbeat. The
heartbeat means "the reminder pass finished", so a daemon whose reminder work keeps failing reads as down.

The daemon writes only `reminder_instances` rows (status columns and the instances it
materialises), `notifications` and `settings.daemon_*`. The one addition (P12, `proactive_tick`) is the day's bundle of
adjustment PROPOSALS (never applied) and their expiry. Delivery is claim-then-send: a conditional
`pending -> claimed` UPDATE (rowcount checked), the send, then one transaction that records the
notification and marks the instances delivered. A crash in between leaves the instance claimed;
it returns to pending after 5 minutes (at-least-once). `UNIQUE(reminder_id, occurrence_key)` and the
claim keep every other path duplicate-free.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from momentum.clock import Clock
from momentum.config import Settings
from momentum.daemon import budget, copy, dnd, prefs, proactive_tick, snooze
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import DeliveryResult, Notification, Notifier
from momentum.services import context
from momentum.timeutil.recurrence import RecurSpecError, next_occurrence
from momentum.timeutil.zones import InvalidZoneError, current_zone, effective_zone, local_to_utc

__all__ = [
    "CATCH_UP_S",
    "HEARTBEAT_KEY",
    "HEARTBEAT_STALE_S",
    "MISSED_S",
    "RESUME_GAP_S",
    "TickResult",
    "daemon_down",
    "heartbeat_age",
    "materialise_reminder",
    "tick",
]

log = logging.getLogger(__name__)

HEARTBEAT_KEY = "daemon_heartbeat_utc"
RESUMED_KEY = "daemon_resumed_utc"
ATTEMPT_KEY = "daemon_attempt_utc"  # start of the last tick, finished or not (resume detection only)
ZONE_PROMPT_KEY = "daemon_zone_prompt"
RESUME_GAP_S = 120
CATCH_UP_S = 180  # late by 3 minutes or more: catch-up digest
MISSED_S = 24 * 3600  # late by 24 hours or more: missed, inbox only
HEARTBEAT_STALE_S = 180  # the web banner appears after 3 minutes
MAX_SEND_ATTEMPTS = 3
MAX_ROUNDS = 100
_LOCAL = "%Y-%m-%dT%H:%M"
ACTION_LABELS = ("Done", "Snooze 10 min", "Snooze 1 h")  # wave 14: 10 min first, as in the console


@dataclass
class TickResult:
    now_utc: int = 0
    resumed: bool = False
    zone_prompted: bool = False
    released_stale: int = 0
    materialised: int = 0
    recomputed: int = 0
    individual: int = 0
    digests: int = 0
    missed: int = 0
    escalated: int = 0
    deferred_soft: int = 0
    muted: int = 0
    cancelled: int = 0
    failed_sends: int = 0
    bundles_created: int = 0
    bundles_notified: int = 0
    daily_plans_sent: int = 0
    adjustments_expired: int = 0


@dataclass(frozen=True)
class _Due:
    id: int
    reminder_id: int
    title: str
    cls: str
    due_local: str
    dst_adjusted: bool
    due_utc: int
    snooze_count: int
    late: int

    @property
    def soft(self) -> bool:
        return self.cls == "soft"


@dataclass
class _Ctx:
    db: sqlite3.Connection
    now: datetime
    now_s: int
    tz: str
    local_date: str
    notifiers: Sequence[Notifier]
    settings: Settings
    dnd_probe: Callable[[], bool | None]
    result: TickResult
    prefs: prefs.NotifyPrefs
    missed_notes: dict[int, tuple[int, int]] = field(default_factory=dict)
    """reminder id -> (inbox row, occurrences it covers) for what this tick marked missed."""


# --------------------------------------------------------------------------- health helpers


def heartbeat_age(db: sqlite3.Connection, clock: Clock) -> float | None:
    """Seconds since the daemon last finished its reminder work, or None when it never has."""
    value = repo.get_setting(db, HEARTBEAT_KEY)
    if value is None:
        return None
    return clock.now_utc().timestamp() - float(value)


def daemon_down(db: sqlite3.Connection, clock: Clock, threshold_s: int = HEARTBEAT_STALE_S) -> bool:
    """Banner data for the web UI: True when the heartbeat is older than `threshold_s` (or missing)."""
    age = heartbeat_age(db, clock)
    return age is None or age > threshold_s


# --------------------------------------------------------------------------- the tick


def tick(
    db: sqlite3.Connection,
    clock: Clock,
    notifiers: Sequence[Notifier],
    settings: Settings,
    *,
    system_zone: Callable[[], str] | None = None,
    dnd_probe: Callable[[], bool | None] | None = None,
) -> TickResult:
    """Run one pass. `system_zone` and `dnd_probe` default to the real desktop and are injectable."""
    now = clock.now_utc().astimezone(UTC)
    now_s = int(now.timestamp())
    result = TickResult(now_utc=now_s)
    settings = context.effective_settings(db, settings)  # what the owner saved in the app wins over config.toml

    # 1. resume detection: compare with the last attempt, so failing ticks do not look like a suspended laptop
    previous = repo.get_setting(db, ATTEMPT_KEY, repo.get_setting(db, HEARTBEAT_KEY))
    with write_tx(db):
        repo.set_setting(db, ATTEMPT_KEY, now_s, now_s)
        if previous is not None and now_s - int(previous) > RESUME_GAP_S:
            result.resumed = True
            repo.set_setting(db, RESUMED_KEY, now_s, now_s)

    # 2. system zone
    system = (system_zone or current_zone)()
    configured = repo.get_setting(db, "current_tz")
    tz = str(configured or system)
    result.zone_prompted = _check_zone(db, now_s, configured, system, tz)

    ctx = _Ctx(
        db=db,
        now=now,
        now_s=now_s,
        tz=tz,
        local_date=budget.local_date(now, tz),
        notifiers=notifiers,
        settings=settings,
        dnd_probe=dnd_probe or dnd.dnd_active,
        result=result,
        prefs=prefs.load(db),
    )

    with write_tx(db):
        result.released_stale = repo.release_stale_claims(db, now_s)

    # 4-8. materialise and process until quiescent (a long absence resolves one instance per round)
    for _ in range(MAX_ROUNDS):
        result.recomputed += _recompute_floating(db, tz)
        result.materialised += _materialise(db, tz)
        if _process_due(ctx) == 0:
            break

    # heartbeat: only now, after the reminder work, so an exception above leaves it to go stale
    with write_tx(db):
        repo.set_setting(db, HEARTBEAT_KEY, now_s, now_s)

    # 9. the day's bundle of adjustment proposals and the optional notices (P12). A failure here never stops reminders.
    try:
        step = proactive_tick.run(
            db,
            now=now,
            tz=tz,
            local_date=ctx.local_date,
            settings=settings,
            send=lambda notification: _send_chain(ctx, notification),
            dnd_probe=ctx.dnd_probe,
        )
    except Exception:
        log.exception("the proactive step failed; reminders are not affected")
    else:
        result.bundles_created, result.bundles_notified = step.created, step.notified
        result.daily_plans_sent, result.adjustments_expired = step.plans, step.expired
    return result


# --------------------------------------------------------------------------- zone


def _check_zone(db: sqlite3.Connection, now_s: int, configured: object, system: str, tz: str) -> bool:
    prompted = repo.get_setting(db, ZONE_PROMPT_KEY)
    if configured is None or system == tz:
        if prompted is not None:
            with write_tx(db):
                repo.set_setting(db, ZONE_PROMPT_KEY, None, now_s)
        return False
    if prompted == system:
        return False  # already asked about this zone; nothing changes until the owner confirms
    title, body = copy.zone_prompt(system)
    with write_tx(db):
        repo.insert_notification(
            db,
            now_s,
            kind="system",
            soft=0,
            local_date=budget.local_date(datetime.fromtimestamp(now_s, UTC), tz),
            title=title,
            body=body,
            channel="inbox_only",
            delivered_ok=0,
        )
        repo.set_setting(db, ZONE_PROMPT_KEY, system, now_s)
    return True


# --------------------------------------------------------------------------- materialise


def _materialise(db: sqlite3.Connection, tz: str) -> int:
    created = 0
    rows = db.execute(
        "SELECT r.id, r.recurrence_id, r.fire_local, r.tz, r.time_mode, r.created_utc,"
        " rc.rrule, rc.dtstart_local, rc.tz AS rc_tz, rc.time_mode AS rc_mode"
        " FROM reminders r LEFT JOIN recurrences rc ON rc.id=r.recurrence_id WHERE r.active=1"
    ).fetchall()
    for row in rows:
        try:
            if row["recurrence_id"] is not None:
                created += _materialise_recurring(db, row, tz)
            elif row["fire_local"] is not None:
                created += _materialise_one_off(db, row, tz)
        except (InvalidZoneError, RecurSpecError, ValueError):
            log.exception("cannot materialise reminder %s", row["id"])
    return created


def materialise_reminder(db: sqlite3.Connection, reminder_id: int, tz: str) -> int | None:
    """The open occurrence of ONE active reminder, created the way a tick would if it does not exist yet (wave 48: the
    web app picks a reminder up for a snooze or a "done" when no reminder clock has). None when the reminder is
    unknown, switched off, or has no open occurrence left (a one-off that was already handled)."""
    row = db.execute(
        "SELECT r.id, r.recurrence_id, r.fire_local, r.tz, r.time_mode, r.created_utc,"
        " rc.rrule, rc.dtstart_local, rc.tz AS rc_tz, rc.time_mode AS rc_mode"
        " FROM reminders r LEFT JOIN recurrences rc ON rc.id=r.recurrence_id WHERE r.active=1 AND r.id=?",
        (reminder_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        if row["recurrence_id"] is not None:
            _materialise_recurring(db, row, tz)
        elif row["fire_local"] is not None:
            _materialise_one_off(db, row, tz)
    except (InvalidZoneError, RecurSpecError, ValueError):
        log.exception("cannot materialise reminder %s", row["id"])
        return None
    found = db.execute(
        "SELECT id FROM reminder_instances WHERE reminder_id=?"
        " AND status IN ('pending','claimed','delivered','snoozed') ORDER BY due_utc DESC, id DESC LIMIT 1",
        (reminder_id,),
    ).fetchone()
    return None if found is None else int(found[0])


def _materialise_one_off(db: sqlite3.Connection, row: sqlite3.Row, tz: str) -> int:
    exists = db.execute("SELECT 1 FROM reminder_instances WHERE reminder_id=? LIMIT 1", (row["id"],)).fetchone()
    if exists is not None:
        return 0
    zone = effective_zone(row["time_mode"], row["tz"], tz)
    resolved = local_to_utc(datetime.fromisoformat(row["fire_local"]), zone)
    with write_tx(db):
        new_id = repo.insert_instance_once(
            db,
            reminder_id=row["id"],
            occurrence_key="once",
            due_local=resolved.local.strftime(_LOCAL),
            tz=zone,
            due_utc=int(resolved.utc.timestamp()),
            dst_adjusted=int(resolved.dst_adjusted),
        )
    return 0 if new_id is None else 1


def _materialise_recurring(db: sqlite3.Connection, row: sqlite3.Row, tz: str) -> int:
    open_instance = db.execute(
        "SELECT 1 FROM reminder_instances WHERE reminder_id=? AND status IN ('pending','claimed','snoozed') LIMIT 1",
        (row["id"],),
    ).fetchone()
    if open_instance is not None:
        return 0  # only the next instance exists; the one after it appears once this one is resolved
    mode = row["rc_mode"] or row["time_mode"]
    zone = effective_zone(mode, row["rc_tz"] or row["tz"], tz)
    after = _after_for(db, row, zone)
    occurrence = next_occurrence(row["rrule"], row["dtstart_local"], zone, after)
    if occurrence is None:
        return 0
    with write_tx(db):
        new_id = repo.insert_instance_once(
            db,
            reminder_id=row["id"],
            occurrence_key=occurrence.occurrence_key,
            due_local=occurrence.local.strftime(_LOCAL),
            tz=zone,
            due_utc=int(occurrence.utc.timestamp()),
            dst_adjusted=int(occurrence.dst_adjusted),
        )
    return 0 if new_id is None else 1  # one instance per round; the caller loops once it is processed


def _after_for(db: sqlite3.Connection, row: sqlite3.Row, zone: str) -> datetime:
    """Search start: just before the local day after the newest key, else the reminder's creation time.

    Keys (not due times) are used so a snooze, which moves due_utc, can never make a day get skipped.
    """
    newest = db.execute(
        "SELECT max(occurrence_key) FROM reminder_instances WHERE reminder_id=?", (row["id"],)
    ).fetchone()[0]
    if newest is not None:
        try:
            next_day = date.fromisoformat(newest) + timedelta(days=1)
        except ValueError:
            next_day = None
        if next_day is not None:
            midnight = local_to_utc(datetime.combine(next_day, time.min), zone).utc
            return midnight.astimezone(UTC) - timedelta(seconds=1)
    return datetime.fromtimestamp(int(row["created_utc"]), UTC)


def _recompute_floating(db: sqlite3.Connection, tz: str) -> int:
    """After the owner confirms a zone switch, move pending floating instances to the new zone."""
    rows = db.execute(
        "SELECT i.id, i.occurrence_key, i.tz AS inst_tz, r.fire_local, rc.dtstart_local"
        " FROM reminder_instances i JOIN reminders r ON r.id=i.reminder_id"
        " LEFT JOIN recurrences rc ON rc.id=r.recurrence_id"
        " WHERE i.status='pending' AND i.snooze_count=0 AND i.tz<>?"
        " AND COALESCE(rc.time_mode, r.time_mode)='floating'",
        (tz,),
    ).fetchall()
    changed = 0
    for row in rows:
        try:
            if row["dtstart_local"] is not None:
                wall = datetime.fromisoformat(f"{row['occurrence_key']}T{row['dtstart_local'].split('T', 1)[1]}")
            elif row["fire_local"] is not None:
                wall = datetime.fromisoformat(row["fire_local"])
            else:
                continue
            resolved = local_to_utc(wall, tz)
        except (InvalidZoneError, ValueError, IndexError):
            log.exception("cannot recompute instance %s", row["id"])
            continue
        with write_tx(db):
            cur = db.execute(
                "UPDATE reminder_instances SET tz=?, due_local=?, due_utc=?, dst_adjusted=?"
                " WHERE id=? AND status='pending'",
                (
                    tz,
                    resolved.local.strftime(_LOCAL),
                    int(resolved.utc.timestamp()),
                    int(resolved.dst_adjusted),
                    row["id"],
                ),
            )
        changed += cur.rowcount
    return changed


# --------------------------------------------------------------------------- policy


def _select_due(ctx: _Ctx) -> list[_Due]:
    rows = ctx.db.execute(
        "SELECT i.id, i.reminder_id, i.due_local, i.due_utc, i.dst_adjusted, i.snooze_count,"
        " r.title, r.class AS cls, r.active FROM reminder_instances i JOIN reminders r ON r.id=i.reminder_id"
        " WHERE i.status='pending' AND i.due_utc<=? ORDER BY i.due_utc, i.id",
        (ctx.now_s,),
    ).fetchall()
    due: list[_Due] = []
    for row in rows:
        if not row["active"]:
            with write_tx(ctx.db):
                if repo.set_instance_status(ctx.db, row["id"], "cancelled", from_statuses=["pending"]):
                    ctx.result.cancelled += 1
            continue
        due.append(
            _Due(
                id=row["id"],
                reminder_id=row["reminder_id"],
                title=row["title"],
                cls=row["cls"],
                due_local=row["due_local"],
                dst_adjusted=bool(row["dst_adjusted"]),
                due_utc=row["due_utc"],
                snooze_count=row["snooze_count"],
                late=ctx.now_s - row["due_utc"],
            )
        )
    return due


def _process_due(ctx: _Ctx) -> int:
    """Apply the policy to every due pending instance. Returns how many were resolved (not deferred)."""
    resolved = 0
    explicit: list[_Due] = []
    soft: list[_Due] = []
    for item in _select_due(ctx):
        if item.late >= MISSED_S:
            resolved += _mark_missed(ctx, item)
        elif snooze.needs_inbox_escalation(item.snooze_count):
            resolved += _escalate(ctx, item)
        elif item.soft:
            soft.append(item)
        else:
            explicit.append(item)
    if prefs.muted(ctx.prefs, "reminder"):
        # Master switch or the Reminders switch is off: nothing goes to the desktop, the inbox still gets it.
        return resolved + sum(_to_inbox(ctx, item) for item in [*explicit, *soft])
    if prefs.snoozed(ctx.prefs, ctx.now_s):
        ctx.result.deferred_soft = len(soft)
        return resolved  # held, not lost: they are still pending and go out when the snooze ends
    resolved += _deliver_group(ctx, explicit, soft=False)
    if soft:
        allowed = budget.soft_allowed(ctx.db, ctx.now, ctx.tz, ctx.settings)
        if allowed <= 0 or not prefs.gap_ok(ctx.db, ctx.prefs, ctx.now_s):
            ctx.result.deferred_soft = len(soft)
        else:
            resolved += _deliver_group(ctx, soft, soft=True)
    return resolved


def _to_inbox(ctx: _Ctx, item: _Due) -> int:
    """A muted reminder: one inbox row, no desktop notification, the instance counts as delivered."""
    with write_tx(ctx.db):
        if not repo.claim_instance(ctx.db, item.id, ctx.now_s):
            return 0
        title, body = copy.reminder(item.title, item.due_local, item.dst_adjusted)
        _insert_row(ctx, "reminder", item.soft, title, body, "inbox_only", 0, None, None, item.id)
        repo.mark_delivered(ctx.db, item.id, ctx.now_s, max(item.late, 0))
    ctx.result.muted += 1
    return 1


def _deliver_group(ctx: _Ctx, group: list[_Due], *, soft: bool) -> int:
    if not group:
        return 0
    if len(group) == 1 and group[0].late < CATCH_UP_S:
        item = group[0]
        title, body = copy.reminder(item.title, item.due_local, item.dst_adjusted)
        return _deliver(
            ctx,
            group,
            lambda claimed: Notification(
                kind="reminder",
                title=title,
                body=body,
                soft=soft,
                instance_id=claimed[0].id,
                actions=ACTION_LABELS,
            ),
            kind="reminder",
            soft=soft,
        )
    catch_up = any(item.late >= CATCH_UP_S for item in group)

    def build(claimed: list[_Due]) -> Notification:
        title, body = copy.digest([(c.title, c.late) for c in claimed], catch_up=catch_up)
        return Notification(kind="digest", title=title, body=body, soft=soft)

    return _deliver(ctx, group, build, kind="digest", soft=soft)


def _mark_missed(ctx: _Ctx, item: _Due) -> int:
    """Too late to show. A repeating reminder gets ONE inbox row per tick, whatever number of days it covers."""
    with write_tx(ctx.db):
        cur = ctx.db.execute(
            "UPDATE reminder_instances SET status='missed', late_by_s=? WHERE id=? AND status='pending'",
            (item.late, item.id),
        )
        if cur.rowcount != 1:
            return 0
        known = ctx.missed_notes.get(item.reminder_id)
        count = 1 if known is None else known[1] + 1
        title, body = copy.missed(item.title, item.late, count)
        if known is None:
            note_id = _insert_row(ctx, "reminder", item.soft, title, body, "inbox_only", 0, None, None, item.id)
        else:
            note_id = known[0]
            ctx.db.execute("UPDATE notifications SET body=?, instance_id=? WHERE id=?", (body, item.id, note_id))
    ctx.missed_notes[item.reminder_id] = (note_id, count)
    ctx.result.missed += 1
    return 1


def _escalate(ctx: _Ctx, item: _Due) -> int:
    """Third snooze used: no desktop notification, one inbox card."""
    with write_tx(ctx.db):
        if not repo.claim_instance(ctx.db, item.id, ctx.now_s):
            return 0
        _insert_row(
            ctx, "reminder", item.soft, item.title, copy.escalation_body(), "inbox_only", 0, None, None, item.id
        )
        repo.mark_delivered(ctx.db, item.id, ctx.now_s, max(item.late, 0))
    ctx.result.escalated += 1
    return 1


# --------------------------------------------------------------------------- claim, send, record


def _insert_row(
    ctx: _Ctx,
    kind: str,
    soft: bool,
    title: str,
    body: str,
    channel: str,
    delivered_ok: int,
    dnd_active: bool | None,
    error: str | None,
    instance_id: int | None,
) -> int:
    return repo.insert_notification(
        ctx.db,
        ctx.now_s,
        instance_id=instance_id,
        kind=kind,
        soft=int(soft),
        local_date=ctx.local_date,
        title=title,
        body=body,
        channel=channel,
        delivered_ok=delivered_ok,
        dnd_active=None if dnd_active is None else int(dnd_active),
        error=error,
    )


def _send_chain(ctx: _Ctx, notification: Notification) -> tuple[DeliveryResult, str]:
    errors: list[str] = []
    for notifier in ctx.notifiers:
        try:
            outcome = notifier.send(notification)
        except Exception as exc:
            errors.append(f"{type(notifier).__name__}: {exc}")
            continue
        if outcome.ok:
            return outcome, str(getattr(notifier, "channel", "desktop"))
        errors.append(outcome.error or f"{type(notifier).__name__} failed")
    return DeliveryResult(ok=False, error="; ".join(errors) or "no notifier configured"), "desktop"


def _deliver(
    ctx: _Ctx,
    members: list[_Due],
    build: Callable[[list[_Due]], Notification],
    *,
    kind: str,
    soft: bool,
) -> int:
    claimed: list[_Due] = []
    with write_tx(ctx.db):
        for member in members:
            if repo.claim_instance(ctx.db, member.id, ctx.now_s):
                claimed.append(member)
    if not claimed:
        return 0
    notification = build(claimed)
    try:
        dnd_active = ctx.dnd_probe()
    except Exception:
        dnd_active = None
    outcome, channel = _send_chain(ctx, notification)
    if outcome.ok:
        with write_tx(ctx.db):
            _insert_row(
                ctx,
                kind,
                soft,
                notification.title,
                notification.body,
                channel,
                1,
                dnd_active,
                None,
                claimed[0].id if kind == "reminder" else None,
            )
            for member in claimed:
                repo.mark_delivered(ctx.db, member.id, ctx.now_s, max(member.late, 0))
        if kind == "digest":
            ctx.result.digests += 1
        else:
            ctx.result.individual += 1
        return len(claimed)
    return _record_failure(ctx, claimed, notification, kind, soft, outcome.error, dnd_active)


def _record_failure(
    ctx: _Ctx,
    claimed: list[_Due],
    notification: Notification,
    kind: str,
    soft: bool,
    error: str | None,
    dnd_active: bool | None,
) -> int:
    """Leave failed instances claimed (the stale-claim rule retries them); give up to the inbox after 3 tries."""
    ctx.result.failed_sends += 1
    resolved = 0
    with write_tx(ctx.db):
        for member in claimed:
            tries = int(
                ctx.db.execute(
                    "SELECT count(*) FROM notifications"
                    " WHERE instance_id=? AND delivered_ok=0 AND channel<>'inbox_only'",
                    (member.id,),
                ).fetchone()[0]
            )
            title, body = (
                (notification.title, notification.body)
                if kind == "reminder"
                else copy.reminder(member.title, member.due_local, member.dst_adjusted)
            )
            if tries + 1 >= MAX_SEND_ATTEMPTS:
                _insert_row(ctx, "reminder", member.soft, title, body, "inbox_only", 0, dnd_active, error, member.id)
                repo.mark_delivered(ctx.db, member.id, ctx.now_s, max(member.late, 0))
                resolved += 1
            else:
                _insert_row(ctx, "reminder", member.soft, title, body, "desktop", 0, dnd_active, error, member.id)
    return resolved
