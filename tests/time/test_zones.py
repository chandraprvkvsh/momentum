"""Zone handling: validation, local<->UTC with DST rules, current-zone reader."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.timeutil import zones
from momentum.timeutil.zones import InvalidZoneError


def L(text: str) -> datetime:
    return datetime.fromisoformat(text)


def Z(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_validate_zone_accepts_iana_and_rejects_junk() -> None:
    assert zones.validate_zone("Europe/Berlin").key == "Europe/Berlin"
    assert zones.validate_zone("UTC").key == "UTC"
    for bad in ("", "Mars/Olympus", "../etc/passwd", "Europe/Berlin\n", "x" * 200, " UTC"):
        with pytest.raises(InvalidZoneError):
            zones.validate_zone(bad)
    with pytest.raises(InvalidZoneError):
        zones.validate_zone(None)  # type: ignore[arg-type]


def test_is_valid_zone() -> None:
    assert zones.is_valid_zone("Asia/Kolkata")
    assert not zones.is_valid_zone("Nope/Nope")


@pytest.mark.parametrize(
    ("tz", "local", "utc", "adjusted_local", "adjusted", "ambiguous"),
    [
        # US spring forward 2027-03-14: 02:30 does not exist -> 03:30 EDT, same instant as 02:30 EST
        ("America/New_York", "2027-03-14T02:30", "2027-03-14T07:30", "2027-03-14T03:30", True, False),
        ("America/New_York", "2027-03-14T01:59", "2027-03-14T06:59", "2027-03-14T01:59", False, False),
        ("America/New_York", "2027-03-14T03:00", "2027-03-14T07:00", "2027-03-14T03:00", False, False),
        # US fall back 2027-11-07: 01:30 happens twice, first (EDT) is used
        ("America/New_York", "2027-11-07T01:30", "2027-11-07T05:30", "2027-11-07T01:30", False, True),
        ("America/New_York", "2027-11-07T02:30", "2027-11-07T07:30", "2027-11-07T02:30", False, False),
        # EU spring 2027-03-28
        ("Europe/London", "2027-03-28T01:30", "2027-03-28T01:30", "2027-03-28T02:30", True, False),
        ("Europe/Berlin", "2027-03-28T02:30", "2027-03-28T01:30", "2027-03-28T03:30", True, False),
        # EU fall 2027-10-31
        ("Europe/London", "2027-10-31T01:30", "2027-10-31T00:30", "2027-10-31T01:30", False, True),
        ("Europe/Berlin", "2027-10-31T02:30", "2027-10-31T00:30", "2027-10-31T02:30", False, True),
        # Sydney fall back 2027-04-04 (02:00-03:00 repeats)
        ("Australia/Sydney", "2027-04-04T02:30", "2027-04-03T15:30", "2027-04-04T02:30", False, True),
        ("Australia/Sydney", "2027-04-04T03:30", "2027-04-03T17:30", "2027-04-04T03:30", False, False),
        # No DST
        ("Asia/Kolkata", "2027-03-14T08:00", "2027-03-14T02:30", "2027-03-14T08:00", False, False),
        ("UTC", "2027-06-01T12:00", "2027-06-01T12:00", "2027-06-01T12:00", False, False),
    ],
)
def test_local_to_utc_rules(
    tz: str, local: str, utc: str, adjusted_local: str, adjusted: bool, ambiguous: bool
) -> None:
    res = zones.local_to_utc(L(local), tz)
    assert res.utc == Z(utc)
    assert res.utc.tzinfo is UTC
    assert res.local == L(adjusted_local)
    assert res.dst_adjusted is adjusted
    assert res.ambiguous is ambiguous
    assert res.tz == tz


def test_local_to_utc_rejects_aware_datetimes() -> None:
    with pytest.raises(ValueError, match="naive"):
        zones.local_to_utc(Z("2027-01-01T00:00"), "UTC")


def test_utc_to_local() -> None:
    assert zones.utc_to_local(Z("2027-01-15T15:00"), "Europe/Berlin") == L("2027-01-15T16:00")
    with pytest.raises(ValueError, match="aware"):
        zones.utc_to_local(L("2027-01-15T15:00"), "UTC")


def test_effective_zone_floating_vs_fixed() -> None:
    assert zones.effective_zone("floating", "America/New_York", "Europe/Berlin") == "Europe/Berlin"
    assert zones.effective_zone("floating", None, "Europe/Berlin") == "Europe/Berlin"
    assert zones.effective_zone("fixed_zone", "America/New_York", "Europe/Berlin") == "America/New_York"
    with pytest.raises(ValueError, match="fixed_zone"):
        zones.effective_zone("fixed_zone", None, "Europe/Berlin")
    with pytest.raises(ValueError, match="time_mode"):
        zones.effective_zone("sometimes", None, "Europe/Berlin")


def test_recompute_utc_floating_follows_zone_fixed_does_not() -> None:
    meds = zones.recompute_utc(L("2027-01-15T08:00"), "floating", None, "America/New_York")
    assert meds.utc == Z("2027-01-15T13:00")
    meds_berlin = zones.recompute_utc(L("2027-01-15T08:00"), "floating", None, "Europe/Berlin")
    assert meds_berlin.utc == Z("2027-01-15T07:00")
    call = zones.recompute_utc(L("2027-01-15T10:00"), "fixed_zone", "America/New_York", "Europe/Berlin")
    assert call.utc == Z("2027-01-15T15:00")
    assert zones.utc_to_local(call.utc, "Europe/Berlin") == L("2027-01-15T16:00")


def test_current_zone_from_symlink(tmp_path: Path) -> None:
    link = tmp_path / "localtime"
    link.symlink_to("../usr/share/zoneinfo/Europe/Berlin")
    assert zones.current_zone(localtime=link, timedatectl=lambda: None) == "Europe/Berlin"
    link2 = tmp_path / "lt2"
    link2.symlink_to("/usr/share/zoneinfo/posix/America/New_York")
    assert zones.current_zone(localtime=link2, timedatectl=lambda: None) == "America/New_York"


def test_current_zone_falls_back_to_timedatectl_then_utc(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    assert zones.current_zone(localtime=missing, timedatectl=lambda: "Asia/Kolkata\n") == "Asia/Kolkata"
    assert zones.current_zone(localtime=missing, timedatectl=lambda: "garbage") == "UTC"
    assert zones.current_zone(localtime=missing, timedatectl=lambda: None) == "UTC"
    plain = tmp_path / "plainfile"
    plain.write_text("not a link")
    assert zones.current_zone(localtime=plain, timedatectl=lambda: "Europe/London") == "Europe/London"
    odd = tmp_path / "odd"
    odd.symlink_to("/somewhere/else/Foo")
    assert zones.current_zone(localtime=odd, timedatectl=lambda: None) == "UTC"
    badzone = tmp_path / "badzone"
    badzone.symlink_to("/usr/share/zoneinfo/Not/AZone")
    assert zones.current_zone(localtime=badzone, timedatectl=lambda: None) == "UTC"


def test_run_timedatectl_handles_missing_binary_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(zones.shutil, "which", lambda _name: None)
    assert zones.run_timedatectl() is None

    monkeypatch.setattr(zones.shutil, "which", lambda _name: "/bin/false")

    def boom(*_a: object, **_k: object) -> object:
        raise OSError("no")

    monkeypatch.setattr(zones.subprocess, "run", boom)
    assert zones.run_timedatectl() is None

    class Done:
        returncode = 1
        stdout = "x"

    monkeypatch.setattr(zones.subprocess, "run", lambda *_a, **_k: Done())
    assert zones.run_timedatectl() is None

    class Ok:
        returncode = 0
        stdout = "Europe/Paris\n"

    monkeypatch.setattr(zones.subprocess, "run", lambda *_a, **_k: Ok())
    assert zones.run_timedatectl() == "Europe/Paris\n"


def test_current_zone_default_args_do_not_crash() -> None:
    assert zones.is_valid_zone(zones.current_zone())
