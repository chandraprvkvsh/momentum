"""Work summary reader: `GET /api/summary` with a bearer token (focus-shield's contract, summary_v1).

Only integers are used: outreach sent this week and the days until each upcoming application deadline. Titles,
names, competitor text and every other field of the reply are ignored. OFF by default (the caller reads it only when
the owner switched it on). The address must be a loopback http URL, the token comes from a file the owner names (never
stored in the database), redirects are not followed, the proxy environment is ignored and the reply size is capped.
"""

from __future__ import annotations

import ipaddress
import json
import re
import stat
import urllib.parse
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import httpx

__all__ = ["MAX_BYTES", "TIMEOUT_S", "WorkFacts", "loopback_base", "read_work_summary"]

TIMEOUT_S = 3.0
MAX_BYTES = 256 * 1024
SUPPORTED_VERSION = 1
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_TOKEN = re.compile(r"^[\x21-\x7e]{8,200}$")


@dataclass(frozen=True)
class WorkFacts:
    available: bool
    reason: str | None = None
    outreach_sent: int | None = None
    outreach_reason: str | None = None
    deadline_days: tuple[int, ...] = ()
    as_of: str | None = None


def loopback_base(url: str) -> str | None:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme != "http" or parts.username or parts.password or not parts.hostname:
        return None
    try:
        if not ipaddress.ip_address(parts.hostname).is_loopback:
            return None
    except ValueError:
        if parts.hostname != "localhost":
            return None
    try:
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _token(path: str, home: Path) -> str | None:
    if not path:
        return None
    target = Path(path)
    try:
        info = target.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
        if not target.resolve().is_relative_to(home.resolve()) or info.st_size > 1024:
            return None
        token = target.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token if _TOKEN.fullmatch(token) else None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _fetch(base: str, token: str, week_start: date, transport: httpx.BaseTransport | None) -> bytes:
    client = httpx.Client(timeout=TIMEOUT_S, trust_env=False, transport=transport, follow_redirects=False)
    request = client.build_request(
        "GET",
        f"{base}/api/summary",
        params={"week_start": week_start.isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    body = bytearray()
    try:
        resp = client.send(request, stream=True)
        try:
            if resp.status_code != 200:
                raise _Refused(f"work summary answered HTTP {resp.status_code}")
            for chunk in resp.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise _Refused("work summary reply too large")
        finally:
            resp.close()
    finally:
        client.close()
    return bytes(body)


class _Refused(Exception):
    pass


def _parse(raw: Any, week_start: date, today: date) -> WorkFacts:
    if not isinstance(raw, dict):
        return WorkFacts(False, "summary is not a JSON object")
    version = raw.get("schema_version")
    if version != SUPPORTED_VERSION or isinstance(version, bool):
        return WorkFacts(False, f"schema_version {str(version)[:20]} is not supported (this app understands 1)")
    if raw.get("app") != "business-hub":
        return WorkFacts(False, "summary is not from business-hub")
    stamp = raw.get("generated_utc")
    if not isinstance(stamp, str) or not _ISO.match(stamp):
        return WorkFacts(False, "generated_utc is missing or malformed")
    week = raw.get("week")
    if isinstance(week, dict) and week.get("start") not in (None, week_start.isoformat()):
        return WorkFacts(
            False, f"summary is for the week of {str(week.get('start'))[:10]}, not {week_start.isoformat()}"
        )
    outreach = raw.get("outreach")
    sent = _count(outreach.get("sent_this_week")) if isinstance(outreach, dict) else None
    sent_reason = None if sent is not None else "the summary has no valid outreach count"
    days: list[int] = []
    apps = raw.get("applications")
    items = apps.get("upcoming_deadlines") if isinstance(apps, dict) else None
    for item in (items if isinstance(items, list) else [])[:10]:
        text = item.get("deadline_date") if isinstance(item, dict) else None
        try:
            due = date.fromisoformat(str(text)[:10])
        except ValueError:
            continue
        if (due - today).days >= 0:
            days.append((due - today).days)
    return WorkFacts(True, None, sent, sent_reason, tuple(sorted(days)), stamp)


def read_work_summary(
    url: str,
    token_file: str,
    week_start: date,
    today: date,
    *,
    transport: httpx.BaseTransport | None = None,
    home: Path | None = None,
) -> WorkFacts:
    """Never raises: every problem becomes `WorkFacts(False, reason)`."""
    try:
        base = loopback_base(url) if url else None
        if base is None:
            return WorkFacts(False, "no local work summary address is set" if not url else "the address must be local")
        token = _token(token_file, home or Path.home())
        if token is None:
            return WorkFacts(False, "API token file missing or unusable")
        try:
            body = _fetch(base, token, week_start, transport)
        except _Refused as exc:
            return WorkFacts(False, str(exc))
        except httpx.HTTPError as exc:
            return WorkFacts(False, f"work app not reachable ({type(exc).__name__})")
        try:
            return _parse(json.loads(body), week_start, today)
        except (ValueError, RecursionError):
            return WorkFacts(False, "work summary reply is not JSON")
    except Exception as exc:  # last resort: a source must never take the page down
        return WorkFacts(False, f"unreadable: {type(exc).__name__}")
