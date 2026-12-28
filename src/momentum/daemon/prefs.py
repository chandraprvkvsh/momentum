"""Notification preferences the person sets in the app (Settings > Notifications), read by the daemon each tick.

Stored in the settings table, next to the quiet hours and the nudge budget the daemon already honours:

- `notify_master`          off: nothing goes to the desktop; every notice is still written to the in-app inbox.
- `notify_kind_<group>`    one switch per group of notification kinds (see `GROUPS`); `DEFAULT_OFF` groups start off.
- `notify_min_gap_min`     minimum minutes between two soft desktop notifications (explicit reminders are exempt).
- `notify_snooze_until`    epoch seconds; until then nothing is sent (held, not lost: due items go out afterwards).

Defaults keep today's behaviour: master on, every older group on (the weekly-review and past-date groups are off),
no minimum gap (0, as before), no snooze.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from momentum.db import repo
from momentum.db.connection import write_tx

__all__ = [
    "DEFAULT_MIN_GAP_MIN",
    "DEFAULT_OFF",
    "GROUPS",
    "SNOOZE_CHOICES_MIN",
    "NotifyPrefs",
    "gap_ok",
    "group_of",
    "load",
    "muted",
    "save_gap",
    "save_switches",
    "set_snooze",
    "snoozed",
]

GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # (id, label, plain description, daemon kinds it covers)
    (
        "reminders",
        "Reminders",
        "The reminders you set, and the catch-up digest after a long absence.",
        ("reminder", "digest"),
    ),
    (
        "plan_checkins",
        "Plan check-ins",
        "The optional short plan for the day. Also needs the daily plan choice on the main Settings page.",
        ("daily_plan",),
    ),
    (
        "adjustments",
        "Suggested adjustments",
        "One notice when the plan looks tight. Also needs the suggestions choice on the main Settings page.",
        ("review_prompt",),
    ),
    (
        "weekly_review",
        "Weekly review",
        "One notice on Sunday that your weekly review is ready to open. Off by default.",
        ("weekly_review",),
    ),
    (
        "balance",
        "Balance check-in",
        "One notice, at most once a week, when several things stack up (for example exercise, relationship time and a "
        "deadline week). Fixed words, no numbers. Off by default.",
        ("balance",),
    ),
    (
        "overdue",
        "Items past their date",
        "A short note, at most every 3 days, when open items have a passed date. Nothing is moved. Off by default.",
        ("overdue",),
    ),
)
DEFAULT_OFF = frozenset({"weekly_review", "overdue", "balance"})
"""Groups that start switched off (the older groups keep their on-by-default behaviour)."""
SNOOZE_CHOICES_MIN = (15, 60)
DEFAULT_MIN_GAP_MIN = 0
MAX_GAP_MIN = 240
_KIND_TO_GROUP = {kind: gid for gid, _l, _d, kinds in GROUPS for kind in kinds}


@dataclass(frozen=True)
class NotifyPrefs:
    master: bool = True
    groups: dict[str, bool] | None = None
    min_gap_min: int = DEFAULT_MIN_GAP_MIN
    snooze_until: int = 0

    def group_on(self, group: str) -> bool:
        default = group not in DEFAULT_OFF
        return default if self.groups is None else self.groups.get(group, default)


def group_of(kind: str) -> str | None:
    return _KIND_TO_GROUP.get(kind)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _switch(db: sqlite3.Connection, gid: str) -> bool:
    saved = repo.get_setting(db, f"notify_kind_{gid}", None)
    return saved is True if gid in DEFAULT_OFF else saved is not False


def load(db: sqlite3.Connection) -> NotifyPrefs:
    master = repo.get_setting(db, "notify_master", True)
    gap = repo.get_setting(db, "notify_min_gap_min", DEFAULT_MIN_GAP_MIN)
    until = repo.get_setting(db, "notify_snooze_until", 0)
    return NotifyPrefs(
        master=master is not False,
        groups={gid: _switch(db, gid) for gid, *_ in GROUPS},
        min_gap_min=gap if _is_int(gap) and 0 <= gap <= MAX_GAP_MIN else DEFAULT_MIN_GAP_MIN,
        snooze_until=until if _is_int(until) else 0,
    )


def muted(prefs: NotifyPrefs, kind: str) -> bool:
    """True when the master switch or this kind's switch is off. Unknown kinds follow the master switch only."""
    if not prefs.master:
        return True
    group = group_of(kind)
    return group is not None and not prefs.group_on(group)


def snoozed(prefs: NotifyPrefs, now_s: int) -> bool:
    return now_s < prefs.snooze_until


def gap_ok(db: sqlite3.Connection, prefs: NotifyPrefs, now_s: int) -> bool:
    """False while the last soft desktop notification is younger than the minimum gap."""
    if prefs.min_gap_min <= 0:
        return True
    last = db.execute(
        "SELECT max(created_utc) FROM notifications WHERE soft=1 AND delivered_ok=1 AND channel<>'inbox_only'"
    ).fetchone()[0]
    return last is None or now_s - int(last) >= prefs.min_gap_min * 60


# --------------------------------------------------------------------------- writes (used by the web page)


def save_switches(db: sqlite3.Connection, *, master: bool, groups: dict[str, bool], now_s: int) -> None:
    with write_tx(db):
        repo.set_setting(db, "notify_master", master, now_s)
        for gid, _label, _desc, _kinds in GROUPS:
            repo.set_setting(db, f"notify_kind_{gid}", bool(groups.get(gid, False)), now_s)


def save_gap(db: sqlite3.Connection, minutes: int, *, now_s: int) -> None:
    if not 0 <= minutes <= MAX_GAP_MIN:
        raise ValueError(f"The minimum gap must be between 0 and {MAX_GAP_MIN} minutes.")
    with write_tx(db):
        repo.set_setting(db, "notify_min_gap_min", minutes, now_s)


def set_snooze(db: sqlite3.Connection, minutes: int, *, now_s: int) -> int:
    """Pause every notification for 15 or 60 minutes (0 clears it). Returns the end time."""
    if minutes not in (0, *SNOOZE_CHOICES_MIN):
        raise ValueError("Snooze lasts 15 or 60 minutes.")
    until = now_s + minutes * 60 if minutes else 0
    with write_tx(db):
        repo.set_setting(db, "notify_snooze_until", until, now_s)
    return until
