"""IANA zones and local<->UTC conversion with the DST rules of PLAN section 3.3.

- A wall time that does not exist (spring-forward gap) is shifted forward by the gap
  (02:30 becomes 03:30) and flagged `dst_adjusted`.
- A wall time that happens twice (fall-back) uses the first occurrence (fold=0).
Nothing here stores a UTC offset; offsets are derived from the zone every time.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "InvalidZoneError",
    "LocalResolution",
    "current_zone",
    "effective_zone",
    "is_valid_zone",
    "local_to_utc",
    "recompute_utc",
    "run_timedatectl",
    "utc_to_local",
    "validate_zone",
]

_ZONE_NAME = re.compile(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}")
_FALLBACK_ZONE = "UTC"


class InvalidZoneError(ValueError):
    """Not a usable IANA zone name."""


def validate_zone(name: str) -> ZoneInfo:
    """Return the ZoneInfo for `name`, or raise InvalidZoneError."""
    if not isinstance(name, str) or len(name) > 64 or _ZONE_NAME.fullmatch(name) is None:
        raise InvalidZoneError(f"not a valid IANA zone name: {name!r}")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise InvalidZoneError(f"unknown time zone: {name!r}") from exc


def is_valid_zone(name: str) -> bool:
    try:
        validate_zone(name)
    except InvalidZoneError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class LocalResolution:
    """Result of placing a naive wall time into a zone."""

    local: datetime
    """Naive wall time actually used (differs from the request only in a DST gap)."""
    tz: str
    utc: datetime
    dst_adjusted: bool = False
    ambiguous: bool = False
    """True when the wall time happened twice; the first occurrence was used."""


def local_to_utc(local: datetime, tz: str) -> LocalResolution:
    """Convert a naive local wall time to UTC using the shifting rules above."""
    if local.tzinfo is not None:
        raise ValueError("local_to_utc needs a naive datetime")
    zone = validate_zone(tz)
    first = local.replace(tzinfo=zone, fold=0)
    utc = first.astimezone(UTC)
    back = utc.astimezone(zone).replace(tzinfo=None)
    if back != local:
        # Spring-forward gap: fold=0 uses the pre-transition offset, which lands the
        # instant after the gap; the wall time of that instant is the shifted time.
        return LocalResolution(local=back, tz=tz, utc=utc, dst_adjusted=True)
    second = local.replace(tzinfo=zone, fold=1)
    ambiguous = first.utcoffset() != second.utcoffset()
    return LocalResolution(local=local, tz=tz, utc=utc, ambiguous=ambiguous)


def utc_to_local(utc: datetime, tz: str) -> datetime:
    """Naive local wall time of an aware instant in `tz`."""
    if utc.tzinfo is None or utc.utcoffset() is None:
        raise ValueError("utc_to_local needs an aware datetime")
    return utc.astimezone(validate_zone(tz)).replace(tzinfo=None)


def effective_zone(time_mode: str, item_tz: str | None, current_tz: str) -> str:
    """Zone an item is evaluated in: floating follows `current_tz`, fixed_zone is pinned."""
    if time_mode == "floating":
        return current_tz
    if time_mode == "fixed_zone":
        if item_tz is None:
            raise ValueError("fixed_zone items need their own tz")
        return item_tz
    raise ValueError(f"unknown time_mode: {time_mode!r}")


def recompute_utc(local: datetime, time_mode: str, item_tz: str | None, current_tz: str) -> LocalResolution:
    """Recompute the derived UTC cache for a stored wall time after a zone or tzdata change."""
    return local_to_utc(local, effective_zone(time_mode, item_tz, current_tz))


# --------------------------------------------------------------------------- system zone


def run_timedatectl() -> str | None:
    """Output of `timedatectl show -p Timezone --value`, or None when unavailable."""
    exe = shutil.which("timedatectl")
    if exe is None:
        return None
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [exe, "show", "-p", "Timezone", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _zone_from_localtime(path: Path) -> str | None:
    try:
        target = str(path.readlink())
    except OSError:
        return None
    marker = "zoneinfo/"
    index = target.find(marker)
    if index < 0:
        return None
    name = target[index + len(marker) :]
    for prefix in ("posix/", "right/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name or None


def current_zone(
    localtime: Path = Path("/etc/localtime"),
    timedatectl: Callable[[], str | None] = run_timedatectl,
) -> str:
    """System zone: `/etc/localtime` symlink, then `timedatectl`, then UTC. Sources are injectable."""
    candidates = (_zone_from_localtime(localtime), (timedatectl() or "").strip() or None)
    for name in candidates:
        if name is not None and is_valid_zone(name):
            return name
    return _FALLBACK_ZONE
