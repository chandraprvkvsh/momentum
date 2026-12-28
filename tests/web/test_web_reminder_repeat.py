"""Repeating reminders through the direct route (`POST /reminders/manual` with `repeat`), wave 40.

Why (tasks E2E, 2026-12-23): "remind me every Monday at 9 am to send the weekly report" could only become a one-off
reminder, because the direct route wrote one-off rows only. A repeating reminder the owner approved in the assistant is
the owner's own explicit action: one recurrence row and one reminder row, no model, audited as actor `user`. The
reminder service then fires every occurrence.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from webhelpers import TZ, Site

from momentum.db import repo
from momentum.services import repeating
from momentum.timeutil.recurrence import next_occurrence


def _rows(site: Site) -> list[dict[str, object]]:
    return [
        dict(r)
        for r in site.db.execute(
            "SELECT r.*, rc.rrule, rc.dtstart_local, rc.time_mode AS rc_mode FROM reminders r "
            "LEFT JOIN recurrences rc ON rc.id=r.recurrence_id ORDER BY r.id"
        )
    ]


@pytest.mark.parametrize(
    ("repeat", "rrule"),
    [
        ("daily", "FREQ=DAILY"),
        ("weekdays", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
        ("weekly:MO", "FREQ=WEEKLY;BYDAY=MO"),
        ("weekly:MO,TH", "FREQ=WEEKLY;BYDAY=MO,TH"),
        ("monthly:5", "FREQ=MONTHLY;BYMONTHDAY=5"),
        ("monthly:-1", "FREQ=MONTHLY;BYMONTHDAY=-1"),
    ],
)
def test_repeat_writes_a_recurrence_and_a_reminder_without_a_model(site: Site, repeat: str, rrule: str) -> None:
    site.app.state.ctx.llm = None
    resp = site.web.post(
        "/reminders/manual", {"title": "Send the weekly report", "when": "2026-12-28T09:00", "repeat": repeat}
    )
    assert resp.status_code == 303
    (rem,) = _rows(site)
    assert rem["title"] == "Send the weekly report" and rem["fire_local"] is None
    assert rem["rrule"] == rrule and rem["dtstart_local"] == "2026-12-28T09:00" and rem["rc_mode"] == "floating"
    assert rem["class"] == "explicit" and rem["active"] == 1 and rem["tz"] == TZ
    assert resp.headers.get("x-reminder-id") == str(rem["id"])
    assert resp.headers.get("x-reminder-repeat") == repeat
    assert site.chat_requests() == []
    actors = [
        a[0] for a in site.db.execute("SELECT actor FROM audit_log WHERE table_name IN('reminders','recurrences')")
    ]
    assert actors and set(actors) == {"user"}


def test_repeat_is_idempotent_for_the_same_title_rule_and_start(site: Site) -> None:
    data = {"title": "Meditate", "when": "2026-12-24T07:00", "repeat": "daily"}
    a = site.web.post("/reminders/manual", data)
    b = site.web.post("/reminders/manual", data)
    assert a.headers["x-reminder-id"] == b.headers["x-reminder-id"]
    assert len(_rows(site)) == 1
    site.web.post("/reminders/manual", {**data, "repeat": "weekdays"})
    assert len(_rows(site)) == 2


@pytest.mark.parametrize(
    "repeat", ["hourly", "weekly:XX", "weekly:", "monthly:0", "monthly:32", "daily;COUNT=1", "x" * 300]
)
def test_unknown_repeat_is_refused_and_writes_nothing(site: Site, repeat: str) -> None:
    resp = site.web.post("/reminders/manual", {"title": "x", "when": "2026-12-24T07:00", "repeat": repeat})
    assert resp.status_code == 303 and "x-reminder-id" not in resp.headers
    assert repo.count_reminders(site.db) == 0
    assert site.db.execute("SELECT count(*) FROM recurrences").fetchone()[0] == 0


def test_repeat_holds_crisis_wording_and_stores_nothing(site: Site) -> None:
    resp = site.web.post(
        "/reminders/manual", {"title": "I want to kill myself", "when": "2026-12-24T07:00", "repeat": "daily"}
    )
    assert resp.status_code == 200 and resp.headers.get("x-capture-outcome") == "held"
    assert repo.count_reminders(site.db) == 0


def test_no_repeat_field_still_writes_a_one_off(site: Site) -> None:
    site.web.post("/reminders/manual", {"title": "Call the bank", "when": "2026-12-24T16:30", "repeat": ""})
    (rem,) = _rows(site)
    assert rem["fire_local"] == "2026-12-24T16:30" and rem["recurrence_id"] is None


def test_the_rule_the_route_writes_is_one_the_reminder_service_can_expand() -> None:
    rule, _words = repeating.rule_for("weekly:MO")
    occ = next_occurrence(rule, "2026-12-28T09:00", TZ, datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
    assert occ is not None and occ.occurrence_key == "2027-01-04"
