"""Builders for small .ics texts (shared by the P13 unit, integration and web tests)."""

from __future__ import annotations


def cal(*bodies: str, head: str = "") -> str:
    parts = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//test//EN", head.strip(), *bodies, "END:VCALENDAR"]
    return "\r\n".join(p for p in parts if p) + "\r\n"


def ev(*lines: str, uid: str | None = "u1") -> str:
    body = ["BEGIN:VEVENT"]
    if uid is not None:
        body.append(f"UID:{uid}")
    body += [*lines, "END:VEVENT"]
    return "\r\n".join(body)


def meeting(uid: str, title: str, start: str, end: str, *extra: str) -> str:
    """A UTC event: `start` and `end` as YYYYMMDDTHHMMSSZ."""
    return ev(f"SUMMARY:{title}", f"DTSTART:{start}", f"DTEND:{end}", *extra, uid=uid)
