"""Property tests (hypothesis) for the time core."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from momentum.timeutil import recurrence as rec
from momentum.timeutil import zones

ZONES = [
    "America/New_York",
    "Europe/London",
    "Europe/Berlin",
    "Australia/Sydney",
    "Asia/Kolkata",
    "America/Los_Angeles",
]
LOCALS = st.datetimes(min_value=datetime(2026, 1, 1), max_value=datetime(2029, 12, 31, 23, 59)).map(
    lambda d: d.replace(second=0, microsecond=0)
)


def _exists(local: datetime, zone: ZoneInfo) -> bool:
    """Independent gap test: a wall time exists when some fold maps back onto itself."""
    for fold in (0, 1):
        back = local.replace(tzinfo=zone, fold=fold).astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        if back == local:
            return True
    return False


@settings(max_examples=300, deadline=None)
@given(local=LOCALS, tz=st.sampled_from(ZONES))
def test_local_utc_local_round_trip(local: datetime, tz: str) -> None:
    zone = ZoneInfo(tz)
    res = zones.local_to_utc(local, tz)
    if _exists(local, zone):
        assert not res.dst_adjusted
        assert res.local == local
        assert zones.utc_to_local(res.utc, tz) == local
    else:
        assert res.dst_adjusted
        assert res.local > local
        assert res.local - local <= timedelta(hours=2)
        assert zones.utc_to_local(res.utc, tz) == res.local
    # converting twice is stable
    assert zones.local_to_utc(res.local, tz).utc == res.utc


@settings(max_examples=60, deadline=None)
@given(
    tz=st.sampled_from(ZONES),
    start=st.datetimes(min_value=datetime(2026, 1, 1), max_value=datetime(2028, 12, 31)).map(
        lambda d: d.replace(second=0, microsecond=0)
    ),
    freq=st.sampled_from(["DAILY", "WEEKLY", "MONTHLY"]),
    interval=st.integers(min_value=1, max_value=3),
)
def test_recurrence_never_duplicates_a_local_date(tz: str, start: datetime, freq: str, interval: int) -> None:
    rule = f"FREQ={freq};INTERVAL={interval}"
    keys: list[str] = []
    last = None
    for occ in rec.occurrences(rule, start.strftime("%Y-%m-%dT%H:%M"), tz):
        keys.append(occ.occurrence_key)
        if last is not None:
            assert occ.utc > last
        last = occ.utc
        if len(keys) == 40:
            break
    assert len(keys) == len(set(keys)) == 40
