"""The optional read-only adapters: fake sources, malformed values, strict read-only open, counts only."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from momentum.balance.adapters import ro
from momentum.balance.adapters.vitalis import read_vitalis
from momentum.balance.adapters.work import MAX_BYTES, loopback_base, read_work_summary
from momentum.balance.week import week_containing

WEEK = week_containing(date(2026, 11, 27), "Europe/London")
CANARY = "PRIVATE-CANARY-TEXT"


# ------------------------------------------------------------------ vitalis


def make_vitalis(path: Path, *, activity: bool = True, sleep: bool = True, sleep_cols: str | None = None) -> Path:
    conn = sqlite3.connect(path)
    if activity:
        conn.execute(
            "CREATE TABLE activity_log(id INTEGER PRIMARY KEY, activity_as_stated TEXT, start_local TEXT, "
            "duration_min INTEGER, notes TEXT, created_utc INTEGER, deleted_utc INTEGER, tz TEXT)"
        )
        rows = [
            (f"{CANARY} run", "2026-11-24T07:00", 40, CANARY, 1, None, "Europe/London"),
            ("walk", "2026-11-24T18:00", 20, None, 1, None, "Europe/London"),  # same day: counts once
            ("swim", "2026-11-26T12:00", 30, None, 1, None, "Europe/London"),
            ("old", "2026-11-10T12:00", 30, None, 1, None, "Europe/London"),  # another week
            ("gone", "2026-11-25T12:00", 30, None, 1, 99, "Europe/London"),  # deleted
            ("nostart", None, 30, None, 1795000000, None, "Europe/London"),  # created 2026-11-22: outside
        ]
        conn.executemany(
            "INSERT INTO activity_log(activity_as_stated,start_local,duration_min,notes,created_utc,deleted_utc,tz) "
            "VALUES (?,?,?,?,?,?,?)",
            [(a, b, c, d, e, f, g) for a, b, c, d, e, f, g in rows],
        )
    if sleep:
        conn.execute(
            sleep_cols
            or "CREATE TABLE sleep_log(id INTEGER PRIMARY KEY, night_of TEXT, bed_local TEXT, "
            "wake_local TEXT, notes TEXT, awakenings_text TEXT, deleted_utc INTEGER)"
        )
        if sleep_cols is None:
            data = [
                ("2026-11-23", "23:00", "07:00", CANARY, CANARY, None),  # 8 h: met
                ("2026-11-24", "2026-11-24T23:30", "2026-11-25T05:30", None, None, None),  # 6 h: logged, short
                ("2026-11-25", "garbage", "07:00", None, None, None),  # unreadable: not counted at all
                ("2026-11-26", "01:00", "01:10", None, None, None),  # 10 min: implausible, not counted
                ("2026-11-27", "22:00", "06:00", None, None, 5),  # deleted
                ("2026-11-02", "23:00", "07:00", None, None, None),  # another week
            ]
            conn.executemany(
                "INSERT INTO sleep_log(night_of,bed_local,wake_local,notes,awakenings_text,deleted_utc) "
                "VALUES (?,?,?,?,?,?)",
                data,
            )
    conn.commit()
    conn.close()
    return path


def test_vitalis_counts_days_and_nights_without_reading_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = make_vitalis(tmp_path / "vitalis.db")
    seen: list[str] = []
    real = ro.open_ro

    def spy(path: Any, home: Any = None) -> sqlite3.Connection:
        conn = real(path, home)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr("momentum.balance.adapters.vitalis.open_ro", spy)
    facts = read_vitalis(db, WEEK, 420, home=tmp_path)
    assert facts.exercise_days == ("2026-11-24", "2026-11-26")
    assert facts.sleep_met_days == ("2026-11-23",)
    assert facts.sleep_logged_days == ("2026-11-23", "2026-11-24")
    assert facts.exercise_reason is None and facts.sleep_reason is None
    selects = " ".join(s for s in seen if s.lstrip().upper().startswith("SELECT")).lower()
    for forbidden in ("activity_as_stated", "notes", "awakenings_text", "duration_min", "select *"):
        assert forbidden not in selects
    assert CANARY not in repr(facts)


def test_vitalis_file_is_never_modified(tmp_path: Path) -> None:
    db = make_vitalis(tmp_path / "vitalis.db")
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    read_vitalis(db, WEEK, 420, home=tmp_path)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["vitalis.db"], "no journal or copy left behind"


def test_the_connection_is_strictly_read_only(tmp_path: Path) -> None:
    db = make_vitalis(tmp_path / "vitalis.db")
    conn = ro.open_ro(db, tmp_path)
    for sql in ("INSERT INTO sleep_log(night_of) VALUES('x')", "CREATE TABLE t(x)", "DELETE FROM activity_log"):
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(sql)
    assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize("path", [None, "", "/nonexistent/vitalis.db"])
def test_vitalis_missing_source_is_unavailable_not_an_exception(path: object, tmp_path: Path) -> None:
    facts = read_vitalis(path, WEEK, 420, home=tmp_path)  # type: ignore[arg-type]
    assert facts.exercise_days is None and facts.sleep_met_days is None
    assert facts.exercise_reason and facts.sleep_reason


def test_vitalis_refuses_symlinks_and_files_outside_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    real = make_vitalis(tmp_path / "outside.db")
    inside = home / "v.db"
    inside.symlink_to(real)
    assert "symlink" in (read_vitalis(inside, WEEK, 420, home=home).exercise_reason or "")
    assert "outside the home" in (read_vitalis(real, WEEK, 420, home=home).exercise_reason or "")


def test_vitalis_one_half_can_fail_while_the_other_works(tmp_path: Path) -> None:
    db = make_vitalis(tmp_path / "v.db", sleep=False)
    facts = read_vitalis(db, WEEK, 420, home=tmp_path)
    assert facts.exercise_days == ("2026-11-24", "2026-11-26")
    assert facts.sleep_met_days is None and "sleep_log is missing" in (facts.sleep_reason or "")


def test_vitalis_column_check_reports_what_is_missing(tmp_path: Path) -> None:
    db = make_vitalis(
        tmp_path / "v.db",
        sleep_cols="CREATE TABLE sleep_log(id INTEGER PRIMARY KEY, night_of TEXT, deleted_utc INTEGER)",
    )
    facts = read_vitalis(db, WEEK, 420, home=tmp_path)
    assert facts.sleep_met_days is None and "no column bed_local, wake_local" in (facts.sleep_reason or "")


def test_vitalis_garbage_file_is_unavailable(tmp_path: Path) -> None:
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a database" * 100)
    facts = read_vitalis(junk, WEEK, 420, home=tmp_path)
    assert facts.exercise_days is None and facts.exercise_reason


# ------------------------------------------------------------------ work summary

TODAY = date(2026, 11, 27)
GOOD: dict[str, Any] = {
    "schema_version": 1, "app": "business-hub", "generated_utc": "2026-11-27T09:00:00Z",
    "week": {"start": "2026-11-23", "end": "2026-11-29"},
    "outreach": {"sent_this_week": 7, "replies_this_week": 2},
    "applications": {"upcoming_deadlines": [
        {"id": 1, "program": f"{CANARY}", "deadline_date": "2026-12-02", "days_left": 99},
        {"id": 2, "program": "late", "deadline_date": "2026-11-20"},  # in the past: ignored
        {"id": 3, "program": "bad", "deadline_date": "soon"},  # malformed: skipped
        "not an object",
    ]},
}  # fmt: skip


def token_file(home: Path, text: str = "tok_0123456789abcdef") -> str:
    path = home / "api_token"
    path.write_text(text)
    return str(path)


def serve(payload: Any = GOOD, status: int = 200, seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return httpx.Response(status, content=body)

    return httpx.MockTransport(handler)


def read(
    home: Path, transport: httpx.BaseTransport, url: str = "http://127.0.0.1:8767", token: str | None = None
) -> Any:
    return read_work_summary(url, token or token_file(home), WEEK.start, TODAY, transport=transport, home=home)


def test_work_summary_reads_integers_only_with_a_bearer_token(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    facts = read(tmp_path, serve(seen=seen))
    assert facts.available and facts.outreach_sent == 7
    assert facts.deadline_days == (5,), "days come from the date, not from the reply's own days_left"
    assert CANARY not in repr(facts)
    (req,) = seen
    assert req.headers["authorization"] == "Bearer tok_0123456789abcdef"
    assert req.url.path == "/api/summary" and req.url.params["week_start"] == "2026-11-23"


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({**GOOD, "schema_version": 2}, "not supported"),
        ({**GOOD, "schema_version": True}, "not supported"),
        ({**GOOD, "app": "other"}, "not from business-hub"),
        ({**GOOD, "generated_utc": "yesterday"}, "generated_utc"),
        ({**GOOD, "week": {"start": "2026-11-16"}}, "week of 2026-11-16"),
        ([1, 2], "not a JSON object"),
        (b"<html>no</html>", "not JSON"),
    ],
)  # fmt: skip
def test_work_summary_inconsistent_replies_are_unavailable_with_a_reason(
    tmp_path: Path, payload: Any, reason: str
) -> None:
    facts = read(tmp_path, serve(payload))
    assert not facts.available and facts.reason is not None and reason in facts.reason


@pytest.mark.parametrize("value", [-1, True, "7", 7.5, None, [7]])
def test_work_summary_malformed_counts_leave_outreach_unavailable_not_wrong(tmp_path: Path, value: Any) -> None:
    facts = read(tmp_path, serve({**GOOD, "outreach": {"sent_this_week": value}}))
    assert facts.available and facts.outreach_sent is None and facts.outreach_reason


def test_work_summary_http_and_network_problems(tmp_path: Path) -> None:
    assert "HTTP 500" in read(tmp_path, serve(GOOD, 500)).reason
    assert "HTTP 302" in read(tmp_path, serve(GOOD, 302)).reason, "redirects are not followed"

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert "not reachable" in read(tmp_path, httpx.MockTransport(boom)).reason


def test_work_summary_oversized_reply_is_refused(tmp_path: Path) -> None:
    big = json.dumps({**GOOD, "pad": "x" * (MAX_BYTES + 10)}).encode()
    assert "too large" in read(tmp_path, serve(big)).reason


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://127.0.0.1:1",
        "http://u:p@127.0.0.1",
        "ftp://127.0.0.1",
        "",
        "http://127.0.0.1:99999",
    ],
)
def test_work_summary_only_talks_to_loopback_http(tmp_path: Path, url: str) -> None:
    seen: list[httpx.Request] = []
    facts = read(tmp_path, serve(seen=seen), url=url)
    assert not facts.available and seen == []
    assert loopback_base(url) is None


def test_loopback_forms_are_accepted() -> None:
    assert loopback_base("http://127.0.0.1:8767") == "http://127.0.0.1:8767"
    assert loopback_base("http://localhost:8767/") == "http://localhost:8767"
    assert loopback_base("http://[::1]:8767") == "http://[::1]:8767"


@pytest.mark.parametrize("text", ["", "short", "has space inside 12345", "line\nbreak123456", "x" * 300])
def test_work_summary_bad_token_files_never_send_a_request(tmp_path: Path, text: str) -> None:
    seen: list[httpx.Request] = []
    facts = read(tmp_path, serve(seen=seen), token=token_file(tmp_path, text))
    assert not facts.available and "token" in facts.reason and seen == []


def test_work_summary_token_must_be_a_regular_file_under_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "t"
    outside.write_text("tok_0123456789abcdef")
    link = home / "link"
    link.symlink_to(outside)
    for path in (str(outside), str(link), str(home / "missing"), str(home)):
        facts = read_work_summary("http://127.0.0.1:1", path, WEEK.start, TODAY, transport=serve(), home=home)
        assert not facts.available and "token" in facts.reason


def test_work_summary_never_leaks_the_token_into_the_reason(tmp_path: Path) -> None:
    facts = read(tmp_path, serve(GOOD, 403))
    assert "tok_0123456789abcdef" not in repr(facts)
