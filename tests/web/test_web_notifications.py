"""Settings > Notifications: switches, quiet hours, budget, gap, pause, the test button, status lines and the inbox."""

from __future__ import annotations

from pathlib import Path

from webhelpers import T0, Site, epoch, text_of

from momentum.daemon import prefs
from momentum.daemon.notifiers import CaptureNotifier
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.interfaces import DeliveryResult, Notification


class Broken:
    channel = "desktop"

    def send(self, notification: Notification) -> DeliveryResult:
        return DeliveryResult(ok=False, error="the notification server is not answering")


def use_notifiers(site: Site, *chain: object) -> None:
    site.app.state.ctx.notifiers = lambda: list(chain)  # type: ignore[attr-defined]


def use_probe(site: Site, reason: str | None) -> None:
    site.app.state.ctx.desktop_probe = lambda: reason  # type: ignore[attr-defined]


def status(site: Site) -> str:
    body = site.web.get("/settings/notifications").text
    return text_of(body.split('id="desktop-status">')[1].split("</p>")[0])


def test_page_shows_every_control(site: Site) -> None:
    page = site.web.get("/settings/notifications")
    assert page.status_code == 200
    body = page.text
    for needle in (
        "Master switch",
        "Reminders",
        "Plan check-ins",
        "Suggested adjustments",
        "Quiet from",
        "Quiet until",
        "Soft nudges per day",
        "Minimum minutes between nudges",
        "Pause 15 minutes",
        "Pause 60 minutes",
        "Send a test notification",
        "Inbox",
        "momentum notify install",
    ):
        assert needle in body, needle
    assert 'name="quiet_start" value="21:30"' in body and 'name="quiet_end" value="08:00"' in body


def test_status_lines_say_working_or_not_available_in_words(site: Site, tmp_path: Path) -> None:
    use_probe(site, "no desktop session bus and no notify-send were found")
    assert status(site) == "Desktop notifications: not available: no desktop session bus and no notify-send were found."
    use_probe(site, None)
    assert "not tested yet" in status(site)
    use_notifiers(site, CaptureNotifier(tmp_path / "cap.jsonl"))
    site.web.post("/settings/notifications/test")
    assert status(site).startswith("Desktop notifications: working")
    use_notifiers(site, Broken())
    site.web.post("/settings/notifications/test")
    assert status(site) == "Desktop notifications: not available: the notification server is not answering"


def test_service_status_follows_the_daemon_heartbeat(site: Site) -> None:
    assert "Reminder service: not running" in text_of(site.web.get("/settings/notifications").text)
    with write_tx(site.db):
        repo.set_setting(site.db, "daemon_heartbeat_utc", epoch(site.now), epoch(site.now))
    assert "Reminder service: running" in text_of(site.web.get("/settings/notifications").text)


def test_test_button_sends_through_the_chain_ignoring_switches_and_lands_in_the_inbox(
    site: Site, tmp_path: Path
) -> None:
    cap = CaptureNotifier(tmp_path / "cap.jsonl")
    use_notifiers(site, cap)
    prefs.save_switches(site.db, master=False, groups={}, now_s=epoch(T0))
    prefs.set_snooze(site.db, 60, now_s=epoch(site.now))
    resp = site.web.post_follow("/settings/notifications/test")
    assert "The test was sent" in resp.text
    assert [(x["kind"], x["title"]) for x in cap.read()] == [("system", "Momentum test notification")]
    row = site.db.execute("SELECT kind, channel, delivered_ok, soft FROM notifications").fetchone()
    assert tuple(row) == ("system", "capture", 1, 0)
    assert "Momentum test notification" in text_of(site.web.get("/settings/notifications").text)


def test_test_button_failure_is_a_friendly_message_and_is_recorded(site: Site) -> None:
    use_notifiers(site, Broken())
    resp = site.web.post_follow("/settings/notifications/test")
    assert resp.status_code == 200 and "could not be shown" in resp.text and "not answering" in resp.text
    row = site.db.execute("SELECT delivered_ok, error FROM notifications").fetchone()
    assert row["delivered_ok"] == 0 and "not answering" in row["error"]
    assert "could not be shown" in text_of(site.web.get("/settings/notifications").text)


def test_test_button_with_no_notifier_at_all_does_not_crash(site: Site) -> None:
    use_notifiers(site)
    assert "no notifier is configured" in site.web.post_follow("/settings/notifications/test").text


def test_switches_are_saved_and_shown(site: Site) -> None:
    site.web.post("/settings/notifications/switches", {"master": "on", "kind_reminders": "on"})
    loaded = prefs.load(site.db)
    assert loaded.master and loaded.group_on("reminders")
    assert not loaded.group_on("plan_checkins") and not loaded.group_on("adjustments")
    body = site.web.get("/settings/notifications").text
    assert 'name="master" value="on" checked' in body and 'name="kind_plan_checkins" value="on" checked' not in body
    site.web.post("/settings/notifications/switches", {})
    assert not prefs.load(site.db).master


def test_weekly_review_and_past_date_switches_start_off_and_can_be_turned_on(site: Site) -> None:
    body = site.web.get("/settings/notifications").text
    assert 'name="kind_weekly_review"' in body and 'name="kind_overdue"' in body
    assert 'name="kind_weekly_review" value="on" checked' not in body
    assert 'name="kind_overdue" value="on" checked' not in body
    assert 'name="kind_reminders" value="on" checked' in body, "the older switches still start on"
    site.web.post("/settings/notifications/switches", {"master": "on", "kind_overdue": "on"})
    loaded = prefs.load(site.db)
    assert loaded.group_on("overdue") and not loaded.group_on("weekly_review")
    body = site.web.get("/settings/notifications").text
    assert 'name="kind_overdue" value="on" checked' in body


def test_quiet_hours_budget_and_gap_are_saved(site: Site) -> None:
    site.web.post("/settings/notifications/quiet", {"quiet_start": "22:15", "quiet_end": "07:45"})
    site.web.post("/settings/notifications/limits", {"budget": "3", "min_gap": "25"})
    body = site.web.get("/settings/notifications").text
    assert 'value="22:15"' in body and 'value="07:45"' in body
    assert 'name="budget" value="3"' in body and 'name="min_gap" value="25"' in body


def test_bad_values_give_a_message_and_change_nothing(site: Site) -> None:
    assert (
        "HH:MM"
        in site.web.post_follow("/settings/notifications/quiet", {"quiet_start": "25:99", "quiet_end": "07:45"}).text
    )
    assert (
        "between 0 and 240"
        in site.web.post_follow("/settings/notifications/limits", {"budget": "3", "min_gap": "999"}).text
    )
    assert (
        "Enter a number" in site.web.post_follow("/settings/notifications/limits", {"budget": "", "min_gap": "5"}).text
    )
    assert prefs.load(site.db).min_gap_min == 0


def test_pause_and_resume(site: Site) -> None:
    resp = site.web.post_follow("/settings/notifications/snooze", {"minutes": "15"})
    assert "paused for 15 minutes" in resp.text
    assert prefs.snoozed(prefs.load(site.db), epoch(site.now))
    assert "Paused for about 15 more minutes" in text_of(site.web.get("/settings/notifications").text)
    assert "on again" in site.web.post_follow("/settings/notifications/snooze", {"minutes": "0"}).text
    assert not prefs.snoozed(prefs.load(site.db), epoch(site.now))
    assert "15 or 60" in site.web.post_follow("/settings/notifications/snooze", {"minutes": "7"}).text


def test_inbox_lists_recent_notices_and_marks_them_read(site: Site) -> None:
    assert "Nothing here yet" in site.web.get("/settings/notifications").text
    with write_tx(site.db):
        repo.insert_notification(
            site.db,
            epoch(site.now),
            kind="reminder",
            soft=0,
            local_date="2026-11-27",
            title="Ring the vet",
            body="Due at 11:00",
            channel="inbox_only",
            delivered_ok=0,
        )
    body = text_of(site.web.get("/settings/notifications").text)
    assert "Ring the vet" in body and "kept in this inbox only" in body and "1 unread" in body
    site.web.post("/settings/notifications/read")
    assert "0 unread" in text_of(site.web.get("/settings/notifications").text)


def test_posts_need_csrf_and_a_good_origin(site: Site) -> None:
    for path in ("test", "switches", "quiet", "limits", "snooze", "read"):
        assert site.web.post(f"/settings/notifications/{path}", csrf=False).status_code == 403
        assert site.web.post(f"/settings/notifications/{path}", origin="http://evil.example").status_code == 403


def test_hostile_text_in_the_inbox_is_escaped(site: Site) -> None:
    with write_tx(site.db):
        repo.insert_notification(
            site.db,
            epoch(site.now),
            kind="reminder",
            soft=0,
            local_date="2026-11-27",
            title="<script>alert(1)</script>",
            body="<img src=x onerror=1>",
            channel="desktop",
            delivered_ok=1,
        )
    body = site.web.get("/settings/notifications").text
    assert "<script>alert(1)</script>" not in body and "<img src=x" not in body
