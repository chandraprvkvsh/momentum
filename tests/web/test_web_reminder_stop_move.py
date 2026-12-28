"""`POST /reminders/{id}/stop` and `/move` (catalogue rows REM-16, 18, 20)."""

from __future__ import annotations

from webhelpers import Site


def _add(site: Site, when: str = "2026-11-27T18:00", repeat: str = "") -> str:
    data = {"title": "call mom", "when": when, "repeat": repeat}
    return str(site.web.post("/reminders/manual", data).headers["x-reminder-id"])


def _one(site: Site, sql: str) -> object:
    return site.db.execute(sql).fetchone()[0]


def test_stop_switches_a_repeating_reminder_off_and_cancels_its_occurrence(site: Site) -> None:
    rid = _add(site, repeat="daily")
    site.web.post(f"/reminders/{rid}/pickup", {})
    resp = site.web.post(f"/reminders/{rid}/stop", {})
    assert resp.headers["x-reminder-stopped"] == rid
    assert _one(site, "SELECT active FROM reminders") == 0
    assert _one(site, "SELECT status FROM reminder_instances") == "cancelled"
    assert "x-reminder-stopped" not in site.web.post(f"/reminders/{rid}/stop", {}).headers


def test_move_changes_the_time_of_a_one_off_and_its_occurrence(site: Site) -> None:
    rid = _add(site)
    site.web.post(f"/reminders/{rid}/pickup", {})
    resp = site.web.post(f"/reminders/{rid}/move", {"when": "2026-11-27T19:00"})
    assert resp.headers["x-reminder-moved"] == rid
    assert _one(site, "SELECT fire_local FROM reminders") == "2026-11-27T19:00"
    assert _one(site, "SELECT due_local FROM reminder_instances") == "2026-11-27T19:00"


def test_move_refuses_a_past_time_and_a_repeating_reminder(site: Site) -> None:
    rid = _add(site)
    assert "x-reminder-moved" not in site.web.post(f"/reminders/{rid}/move", {"when": "2020-01-01T09:00"}).headers
    again = _add(site, repeat="daily")
    assert "x-reminder-moved" not in site.web.post(f"/reminders/{again}/move", {"when": "2026-11-28T09:00"}).headers


def test_move_clears_the_snooze_so_the_new_time_follows_a_zone_change(site: Site) -> None:
    """A moved reminder is a fresh time: a leftover snooze count would keep it in the old zone (and escalate it)."""
    rid = _add(site)
    site.web.post(f"/reminders/{rid}/pickup", {})
    site.db.execute("UPDATE reminder_instances SET snooze_count=3")
    resp = site.web.post(f"/reminders/{rid}/move", {"when": "2026-11-28T09:30"})
    assert resp.headers["x-reminder-moved"] == rid
    assert _one(site, "SELECT snooze_count FROM reminder_instances") == 0
