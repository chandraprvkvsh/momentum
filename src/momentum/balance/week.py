"""The balance week: Monday to Sunday in the owner's local zone, with DST-correct UTC bounds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from momentum._core.timeutil.zones import local_to_utc, utc_to_local

__all__ = ["Week", "week_containing", "week_of"]


@dataclass(frozen=True)
class Week:
    start: date
    """The Monday."""
    end: date
    """The Sunday (inclusive)."""
    tz: str

    @property
    def start_utc(self) -> datetime:
        return local_to_utc(datetime.combine(self.start, time()), self.tz).utc

    @property
    def end_utc(self) -> datetime:
        """The start of the next Monday: exclusive upper bound."""
        return local_to_utc(datetime.combine(self.end + timedelta(days=1), time()), self.tz).utc

    def days_left(self, today: date) -> int:
        """Days still open in this week, counting today (Friday gives 3). 0 once the week is over."""
        if today < self.start:
            return 7
        if today > self.end:
            return 0
        return (self.end - today).days + 1

    def contains(self, day: date) -> bool:
        return self.start <= day <= self.end


def week_containing(day: date, tz: str) -> Week:
    monday = day - timedelta(days=day.weekday())
    return Week(monday, monday + timedelta(days=6), tz)


def week_of(now_utc: datetime, tz: str) -> Week:
    """The week that holds this instant, by the local calendar of `tz`."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    return week_containing(utc_to_local(now_utc, tz).date(), tz)
