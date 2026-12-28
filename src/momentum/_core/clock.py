"""Injectable clocks. Production code asks a Clock for the time; tests use FakeClock."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


__all__ = ["Clock", "FakeClock", "SystemClock"]


@runtime_checkable
class Clock(Protocol):
    """Source of the current time. Production uses SystemClock; tests use FakeClock."""

    def now_utc(self) -> datetime:
        """Return the current instant as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    """The real wall clock, always timezone-aware UTC."""

    def now_utc(self) -> datetime:
        return datetime.now(UTC)


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("FakeClock needs a timezone-aware datetime")
    return value.astimezone(UTC)


class FakeClock:
    """A controllable clock for tests. Time only moves when told to."""

    def __init__(self, start: datetime) -> None:
        self._now = _require_aware(start)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta | float) -> None:
        """Move forward by a timedelta or a number of seconds. Going backwards needs set()."""
        step = delta if isinstance(delta, timedelta) else timedelta(seconds=delta)
        if step < timedelta(0):
            raise ValueError("advance() cannot go backwards; use set()")
        self._now += step

    def set(self, moment: datetime) -> None:
        self._now = _require_aware(moment)
