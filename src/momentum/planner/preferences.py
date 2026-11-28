"""Accepted planning preferences as extra availability windows (ADDENDUM-3 D8, phase P13). Pure.

`no_tasks_before` and `no_tasks_after` (HH:MM, stored in settings once the owner accepted them) become one
`unavailable` window per weekday, so placement, the focus list and every other reader of the availability grid
honour them without knowing about preferences. They are only applied when the grid already says when work can
happen: with no free time known, a limit would leave nothing to plan in.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import time
from typing import Any

from momentum.interfaces import AvailabilityWindow

__all__ = ["LIMIT_KEYS", "apply", "valid_limit"]

LIMIT_KEYS = ("no_tasks_before", "no_tasks_after")
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_POSITIVE = ("work", "focus_high", "focus_low")


def valid_limit(value: Any) -> time | None:
    """The time of a stored limit, or None for anything that is not exactly HH:MM."""
    match = _HHMM.fullmatch(value) if isinstance(value, str) else None
    return None if match is None else time(int(match.group(1)), int(match.group(2)))


def apply(availability: Sequence[AvailabilityWindow], prefs: Mapping[str, Any]) -> tuple[AvailabilityWindow, ...]:
    base = tuple(availability)
    if not isinstance(prefs, Mapping):
        return base
    if not any(w.kind in _POSITIVE for w in base):
        return base
    extra: list[AvailabilityWindow] = []
    midnight = time(0, 0)
    before, after = valid_limit(prefs.get("no_tasks_before")), valid_limit(prefs.get("no_tasks_after"))
    for weekday in range(7):
        if before is not None and before != midnight:
            extra.append(AvailabilityWindow(weekday, midnight, before, "unavailable"))
        if after is not None and after != midnight:
            extra.append(AvailabilityWindow(weekday, after, midnight, "unavailable"))
    return base + tuple(extra)
