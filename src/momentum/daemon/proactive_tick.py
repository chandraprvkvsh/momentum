"""The daemon's proactive step (ADDENDUM-3 P12): create the day's bundle of adjustment proposals and, only if the
person turned it on, send ONE soft notification about it. The same step sends the optional daily plan notification.

The daemon never applies a change and never calls a model. It writes `proposals` (origin `adjustment`, status
`proposed`, through `services.proactive`), flips its own unanswered ones to `expired`, writes `notifications`, and keeps
its claim state in `settings.daemon_notice:*`. Committed blocks, reminders and tasks are not touched.

What limits it (all in addition to the guards inside `services.proactive`):

- a soft notification counts against the daily nudge budget and never goes out in quiet hours;
- Do Not Disturb holds it back (the card in the app stays, and it is sent later if DND ends while it is still open);
- a recent crisis-held capture silences it (the in-app card is passive and stays);
- claim-then-send: the claim is written before the send and the delivery after it. A crash in between leaves a claim
  that goes stale after 5 minutes, then it is sent once more (at-least-once, like reminders). A failed send is tried
  up to 3 times, then an inbox-only row is written and it is never sent again.

The heavy part (reading the whole plan) runs at most every 15 minutes; the cheap part (expiry, an open bundle waiting
to be announced) runs on every tick.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from momentum.config import Settings
from momentum.daemon import budget, copy, prefs
from momentum.daemon.notifiers import LinkedNotification
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import DeliveryResult, Notification, NotificationKind
from momentum.services import context, proactive

__all__ = [
    "BALANCE_CHECKED_KEY",
    "BALANCE_LINK",
    "BUNDLE_LINK",
    "CHECKED_KEY",
    "CHECK_EVERY_S",
    "MAX_SEND_ATTEMPTS",
    "NOTICE_KEEP_S",
    "NOTICE_PREFIX",
    "OVERDUE_COOLDOWN_S",
    "OVERDUE_SENT_KEY",
    "PLAN_LINK",
    "REVIEW_LINK",
    "Outcome",
    "run",
]

CHECK_EVERY_S = 900
CHECKED_KEY = "daemon_proactive_checked_utc"
NOTICE_PREFIX = "daemon_notice:"
NOTICE_KEEP_S = 14 * 24 * 3600
BUNDLE_LINK = "/#adjustments"
"""Today's 'Suggested adjustments' section."""
PLAN_LINK = "/"
REVIEW_LINK = "/review"
BALANCE_LINK = "/balance"
BALANCE_CHECKED_KEY = "daemon_balance_checked_utc"
"""The balance check reads a week of facts, so it runs at most every 15 minutes, and only once a week can it notify."""
OVERDUE_COOLDOWN_S = proactive.COOLDOWN_S
"""The past-date notice is sent at most once in 72 hours, however many items are past their date."""
OVERDUE_SENT_KEY = "daemon_overdue_sent_utc"
MAX_SEND_ATTEMPTS = 3

Send = Callable[[Notification], tuple[DeliveryResult, str]]


@dataclass
class Outcome:
    created: int = 0
    notified: int = 0
    plans: int = 0
    expired: int = 0
    weekly: int = 0
    past_date: int = 0
    balance: int = 0


def _effective(db: sqlite3.Connection, base: Settings) -> Settings:
    """The config file's settings with whatever the person saved in the app on top (the same keys the web reads)."""
    return context.effective_settings(db, base)


def _state(db: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    value = repo.get_setting(db, key)
    return value if isinstance(value, dict) else None


def _waiting(state: dict[str, Any] | None, now_s: int) -> bool:
    """True when this notice is finished, or another attempt claimed it a moment ago."""
    if state is None:
        return False
    if state.get("state") in ("sent", "gave_up"):
        return True
    return state.get("state") == "claimed" and now_s - int(state.get("claimed_utc", 0)) < repo.STALE_CLAIM_SECONDS


def _may_nudge(
    db: sqlite3.Connection, now: datetime, tz: str, held: Settings, dnd_probe: Callable[[], bool | None], kind: str
) -> tuple[bool, bool | None]:
    """(allowed, dnd). The preference switches, a snooze, the minimum gap, quiet hours, the budget, a crisis hold and
    Do Not Disturb each say no. A refused notice stays open and is tried again on a later tick."""
    chosen, now_s = prefs.load(db), int(now.timestamp())
    if prefs.muted(chosen, kind) or prefs.snoozed(chosen, now_s) or not prefs.gap_ok(db, chosen, now_s):
        return False, None
    if budget.soft_allowed(db, now, tz, held) <= 0 or proactive.crisis_hold_active(db, now=now):
        return False, None
    try:
        dnd = dnd_probe()
    except Exception:
        dnd = None
    return dnd is not True, dnd


def _prune(db: sqlite3.Connection, now_s: int) -> None:
    repo.delete_settings_older_than(db, NOTICE_PREFIX, now_s - NOTICE_KEEP_S)


def _send_once(
    db: sqlite3.Connection,
    *,
    now_s: int,
    local_date: str,
    key: str,
    kind: NotificationKind,
    title: str,
    body: str,
    link: str,
    dnd: bool | None,
    send: Send,
) -> bool:
    """Claim, send, record. True when it was delivered."""
    with write_tx(db):
        state = _state(db, key)
        if _waiting(state, now_s):  # re-checked under the write lock
            return False
        tries = int(state.get("tries", 0)) if state else 0
        repo.set_setting(
            db,
            key,
            {"state": "claimed", "claimed_utc": now_s, "tries": tries, "title": title, "body": body},
            now_s,
        )
        _prune(db, now_s)
    outcome, channel = send(LinkedNotification(kind=kind, title=title, body=body, soft=True, open_path=link))
    row: dict[str, Any] = {
        "kind": kind,
        "soft": 1,
        "local_date": local_date,
        "title": title,
        "body": body,
        "dnd_active": None if dnd is None else int(dnd),
    }
    if outcome.ok:
        with write_tx(db):
            repo.insert_notification(db, now_s, channel=channel, delivered_ok=1, error=None, **row)
            repo.set_setting(db, key, {"state": "sent", "sent_utc": now_s}, now_s)
        return True
    with write_tx(db):
        tries += 1
        if tries >= MAX_SEND_ATTEMPTS:
            repo.insert_notification(db, now_s, channel="inbox_only", delivered_ok=0, error=outcome.error, **row)
            repo.set_setting(db, key, {"state": "gave_up", "tries": tries}, now_s)
        else:
            repo.insert_notification(db, now_s, channel="desktop", delivered_ok=0, error=outcome.error, **row)
            repo.set_setting(
                db,
                key,
                {"state": "claimed", "claimed_utc": now_s, "tries": tries, "title": title, "body": body},
                now_s,
            )
    return False


def _notify_bundle(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    held: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
) -> int:
    bundle = proactive.open_bundle(db, now=now)
    if not bundle:
        return 0
    now_s = int(now.timestamp())
    key = f"{NOTICE_PREFIX}bundle:{bundle[0].batch_id}"
    if _waiting(_state(db, key), now_s):
        return 0
    allowed, dnd = _may_nudge(db, now, tz, held, dnd_probe, "review_prompt")
    if not allowed:
        return 0
    title, body = copy.bundle_notice(min(len(bundle), proactive.BUNDLE_MAX))
    sent = _send_once(
        db, now_s=now_s, local_date=local_date, key=key, kind="review_prompt", title=title, body=body,
        link=BUNDLE_LINK, dnd=dnd, send=send,
    )  # fmt: skip
    return int(sent)


def _send_daily_plan(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    held: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
    gate_open: bool,
) -> tuple[int, bool]:
    """(sent, did the heavy read). One per local day, only when the person turned it on and something is planned."""
    now_s = int(now.timestamp())
    key = f"{NOTICE_PREFIX}daily_plan:{local_date}"
    state = _state(db, key)
    if _waiting(state, now_s):
        return 0, False
    allowed, dnd = _may_nudge(db, now, tz, held, dnd_probe, "daily_plan")
    if not allowed:
        return 0, False
    heavy = False
    if state is not None and "title" in state:  # a retry sends the same words
        title, body = str(state["title"]), str(state["body"])
    else:
        if not gate_open:
            return 0, False
        heavy = True
        facts = proactive.daily_plan_facts(db, now=now, tz=tz, settings=held)
        if facts is None:
            return 0, heavy
        title, body = copy.daily_plan_notice(facts.count, facts.load_min, facts.cap_min, facts.titles)
    sent = _send_once(
        db, now_s=now_s, local_date=local_date, key=key, kind="daily_plan", title=title, body=body,
        link=PLAN_LINK, dnd=dnd, send=send,
    )  # fmt: skip
    return int(sent), heavy


def _send_weekly_review(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    held: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
) -> int:
    """One notice on the local Sunday that the weekly review is ready (stored as a `review_prompt`).

    Sunday only: a Sunday missed to quiet hours, Do Not Disturb or the budget is not made up on Monday.
    """
    monday = proactive.weekly_review_week(db, now=now, tz=tz)
    if monday is None:
        return 0
    now_s = int(now.timestamp())
    key = f"{NOTICE_PREFIX}weekly_review:{monday}"
    if _waiting(_state(db, key), now_s):
        return 0
    allowed, dnd = _may_nudge(db, now, tz, held, dnd_probe, "weekly_review")
    if not allowed:
        return 0
    title, body = copy.weekly_review_notice()
    sent = _send_once(
        db, now_s=now_s, local_date=local_date, key=key, kind="review_prompt", title=title, body=body,
        link=REVIEW_LINK, dnd=dnd, send=send,
    )  # fmt: skip
    return int(sent)


def _send_balance(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    held: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
) -> int:
    """One notice per week, only when the Balance page's early warning is active (stored as a `review_prompt`).

    Same gates as every soft nudge (switch, snooze, gap, quiet hours, budget, crisis hold, Do Not Disturb). The words
    are fixed and carry no numbers or details. A refused or unreadable check is simply tried again later.
    """
    from momentum.balance import service as balance_service
    from momentum.balance.week import week_of

    now_s = int(now.timestamp())
    key = f"{NOTICE_PREFIX}balance:{week_of(now, tz).start.isoformat()}"
    state = _state(db, key)
    if _waiting(state, now_s):
        return 0
    if state is None:
        last = repo.get_setting(db, BALANCE_CHECKED_KEY)
        if isinstance(last, int) and now_s - last < CHECK_EVERY_S:
            return 0
    allowed, dnd = _may_nudge(db, now, tz, held, dnd_probe, "balance")
    if not allowed:
        return 0
    if state is None:  # not yet decided this week: look at the facts (a failing look must not repeat every tick)
        with write_tx(db):
            repo.set_setting(db, BALANCE_CHECKED_KEY, now_s, now_s)
        try:
            view = balance_service.gather(db, now=now, tz=tz, settings=held)
        except Exception:
            return 0
        if view.warning is None:
            return 0
    title, body = copy.balance_notice()
    sent = _send_once(
        db, now_s=now_s, local_date=local_date, key=key, kind="review_prompt", title=title, body=body,
        link=BALANCE_LINK, dnd=dnd, send=send,
    )  # fmt: skip
    return int(sent)


def _send_past_date(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    held: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
) -> int:
    """One calm notice about open items whose date has passed (stored as a `digest`), at most every 72 hours."""
    now_s = int(now.timestamp())
    last = repo.get_setting(db, OVERDUE_SENT_KEY)
    if isinstance(last, int) and now_s - last < OVERDUE_COOLDOWN_S:
        return 0
    key = f"{NOTICE_PREFIX}past_date:{local_date}"
    state = _state(db, key)
    if _waiting(state, now_s):
        return 0
    if state is not None and "title" in state:  # a retry sends the same words
        title, body = str(state["title"]), str(state["body"])
    else:
        facts = proactive.past_date_facts(db, now=now, tz=tz)
        if facts is None:
            return 0
        title, body = copy.past_date_notice(facts.count, facts.titles)
    allowed, dnd = _may_nudge(db, now, tz, held, dnd_probe, "overdue")
    if not allowed:
        return 0
    sent = _send_once(
        db, now_s=now_s, local_date=local_date, key=key, kind="digest", title=title, body=body,
        link=PLAN_LINK, dnd=dnd, send=send,
    )  # fmt: skip
    if sent:
        with write_tx(db):
            repo.set_setting(db, OVERDUE_SENT_KEY, now_s, now_s)
    return int(sent)


def run(
    db: sqlite3.Connection,
    *,
    now: datetime,
    tz: str,
    local_date: str,
    settings: Settings,
    send: Send,
    dnd_probe: Callable[[], bool | None],
) -> Outcome:
    """One pass. Takes no model: the signature has none and the services it calls have none."""
    out = Outcome()
    out.expired = proactive.expire_stale(db, now=now)
    mode = proactive.get_mode(db)
    daily_on = proactive.get_daily_plan_notify(db)
    chosen = prefs.load(db)
    weekly_on = not prefs.muted(chosen, "weekly_review")
    past_on = not prefs.muted(chosen, "overdue")
    balance_on = not prefs.muted(chosen, "balance")
    if mode == "off" and not daily_on and not (weekly_on or past_on or balance_on):
        return out
    held = _effective(db, settings)
    now_s = int(now.timestamp())
    last = repo.get_setting(db, CHECKED_KEY)
    gate_open = last is None or now_s - int(last) >= CHECK_EVERY_S
    quiet = budget.in_quiet(now, tz, held)
    heavy = False
    if mode != "off" and gate_open and not quiet:
        heavy = True
        with write_tx(db):
            repo.set_setting(db, CHECKED_KEY, now_s, now_s)  # first: a failing check must not run every 30 seconds
        out.created = int(proactive.create_bundle(db, now=now, tz=tz, settings=held).status == "created")
    if mode == "notify":
        out.notified = _notify_bundle(
            db, now=now, tz=tz, local_date=local_date, held=held, send=send, dnd_probe=dnd_probe
        )
    if daily_on:
        out.plans, plan_heavy = _send_daily_plan(
            db, now=now, tz=tz, local_date=local_date, held=held, send=send, dnd_probe=dnd_probe,
            gate_open=gate_open,
        )  # fmt: skip
        if plan_heavy and not heavy:
            with write_tx(db):
                repo.set_setting(db, CHECKED_KEY, now_s, now_s)
    if weekly_on:
        out.weekly = _send_weekly_review(
            db, now=now, tz=tz, local_date=local_date, held=held, send=send, dnd_probe=dnd_probe
        )
    if balance_on:
        out.balance = _send_balance(
            db, now=now, tz=tz, local_date=local_date, held=held, send=send, dnd_probe=dnd_probe
        )
    if past_on:
        out.past_date = _send_past_date(
            db, now=now, tz=tz, local_date=local_date, held=held, send=send, dnd_probe=dnd_probe
        )
    return out
