"""`POST /reminders/{id}/pickup`: an occurrence for a reminder the reminder clock has not picked up yet.

Why (wave 48): the assistant speaks a due reminder itself when no reminder clock (`momentum daemon`) runs, for example
with a console-started Planner whose clock is down. Such a reminder has no `reminder_instances` row, so "snooze that for
ten minutes" and "done" had nothing to act on and the assistant could only answer that it cannot be snoozed. This route
creates the occurrence exactly as the clock would (same function, idempotent) and returns its id; the existing
`/instances/{id}/snooze` and `/instances/{id}/ack` routes then do the rest.
"""

from __future__ import annotations

from webhelpers import Site

from momentum.config import Settings
from momentum.daemon.notifiers import CaptureNotifier
from momentum.daemon.tick import tick


def _add(site: Site, title: str = "take a water break", when: str = "2026-11-27T10:05") -> str:
    resp = site.web.post("/reminders/manual", {"title": title, "when": when})
    assert resp.status_code == 303
    return str(resp.headers["x-reminder-id"])


def _instances(site: Site) -> list[dict[str, object]]:
    return [dict(r) for r in site.db.execute("SELECT * FROM reminder_instances ORDER BY id")]


def test_pickup_creates_the_one_occurrence_and_returns_its_id(site: Site) -> None:
    rid = _add(site)
    assert _instances(site) == []
    resp = site.web.post(f"/reminders/{rid}/pickup", {})
    assert resp.status_code == 303
    (inst,) = _instances(site)
    assert resp.headers["x-reminder-instance-id"] == str(inst["id"])
    assert inst["reminder_id"] == int(rid) and inst["status"] == "pending"
    assert inst["due_local"] == "2026-11-27T10:05" and inst["occurrence_key"] == "once"


def test_pickup_is_idempotent_and_the_clock_does_not_add_a_second_occurrence(site: Site) -> None:
    rid = _add(site)
    a = site.web.post(f"/reminders/{rid}/pickup", {})
    b = site.web.post(f"/reminders/{rid}/pickup", {})
    assert a.headers["x-reminder-instance-id"] == b.headers["x-reminder-instance-id"]
    tick(site.db, site.clock, [CaptureNotifier(site.path / "cap.jsonl")], Settings(), system_zone=lambda: site.tz)
    assert len(_instances(site)) == 1


def test_picked_up_reminder_can_be_snoozed_and_acknowledged_through_the_instance_routes(site: Site) -> None:
    rid = _add(site)
    iid = site.web.post(f"/reminders/{rid}/pickup", {}).headers["x-reminder-instance-id"]
    site.web.post(f"/instances/{iid}/snooze", {"option": "10m"})
    (inst,) = _instances(site)
    assert inst["status"] == "pending" and inst["snooze_count"] == 1
    assert inst["due_utc"] == int(site.clock.now_utc().timestamp()) + 600
    site.web.post(f"/instances/{iid}/ack", {})
    assert _instances(site)[0]["status"] == "acknowledged"
    # handled: nothing left to pick up, and no new occurrence appears
    again = site.web.post(f"/reminders/{rid}/pickup", {})
    assert again.status_code == 303 and "x-reminder-instance-id" not in again.headers
    assert len(_instances(site)) == 1


def test_pickup_refuses_an_unknown_or_switched_off_reminder_and_writes_nothing(site: Site) -> None:
    resp = site.web.post("/reminders/999/pickup", {})
    assert resp.status_code == 303 and "x-reminder-instance-id" not in resp.headers
    rid = _add(site)
    site.db.execute("UPDATE reminders SET active=0 WHERE id=?", (rid,))
    resp = site.web.post(f"/reminders/{rid}/pickup", {})
    assert resp.status_code == 303 and "x-reminder-instance-id" not in resp.headers
    assert _instances(site) == []
