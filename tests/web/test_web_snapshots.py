"""Render every page once from invented data. Set UI_SNAPSHOTS=1 to write docs/ui-snapshots/ (otherwise tmp)."""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path

from webhelpers import PAGES, Site, add_block, add_reminder, add_task, epoch, item, parse_reply

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import context, tasks_ops

ROOT = Path(__file__).resolve().parents[2]
NAMES = {
    "/": "today",
    "/capture": "capture",
    "/plan": "plan",
    "/plan/morning": "plan-morning",
    "/goals": "goals",
    "/reminders": "reminders",
    "/review": "review",
    "/context": "context",
    "/settings": "settings",
    "/doctor": "doctor",
}


def seed(site: Site) -> None:
    """Invented people and chores only."""
    now = site.now
    report = add_task(site.db, "Write the garden club newsletter", estimate_min=60)
    add_task(site.db, "Water the herbs", estimate_min=10, due_date="2026-11-27")
    add_task(site.db, "Book the boiler service", estimate_min=20)
    old = add_task(site.db, "Sort the shed", estimate_min=45)
    add_block(
        site.db, report, now + timedelta(hours=1), now + timedelta(hours=2), title="Write the garden club newsletter"
    )
    add_block(site.db, old, now - timedelta(days=1, hours=3), now - timedelta(days=1, hours=2), title="Sort the shed")
    add_reminder(site.db, "Take the evening tablet", now + timedelta(hours=9))
    done = add_task(site.db, "Post the birthday card", estimate_min=10)
    tasks_ops.mark_done(site.db, done, now=now, actual_min=15)
    with write_tx(site.db):
        gid = repo.insert_goal(
            site.db, epoch(now), statement="Walk 5 km without stopping by March", target_date="2027-03-31"
        )
        pid = repo.insert_project(site.db, epoch(now), goal_id=gid, title="Build up weekly walks")
        repo.insert_task(
            site.db,
            epoch(now),
            project_id=pid,
            title="Walk to the post box and back",
            next_action="Walk to the post box",
        )
        repo.set_setting(site.db, "daemon_heartbeat_utc", epoch(now), epoch(now))
        repo.insert_notification(
            site.db,
            epoch(now),
            kind="reminder",
            soft=0,
            local_date="2026-11-27",
            title="Take the morning tablet",
            body="Due 08:00",
            channel="desktop",
            delivered_ok=1,
            dnd_active=0,
        )
    context.save_section(site.db, "routines", "Tea at 07:30, short walk after lunch.", now=now)
    context.save_section(site.db, "constraints", "Library volunteering on Tuesday mornings.", now=now)
    site.web.post("/context/availability/add", {"weekday": "0", "start": "09:00", "end": "12:00", "kind": "focus_high"})
    site.reply(
        parse_reply(
            [
                item("task", "Ring Dana about the fence", "ring Dana about the fence"),
                item(
                    "reminder",
                    "Call the optician",
                    "call the optician",
                    when={"type": "relative_day", "days": 1, "time": "09:30"},
                ),
            ]
        )
    )
    site.web.post(
        "/capture", {"text": "ring Dana about the fence and call the optician tomorrow at 9:30", "source": "text"}
    )
    site.web.post("/plan/propose", {})


def test_every_page_renders_and_snapshots_are_written(site: Site, tmp_path: Path) -> None:
    seed(site)
    out = ROOT / "docs" / "ui-snapshots" if os.environ.get("UI_SNAPSHOTS") else tmp_path / "ui-snapshots"
    out.mkdir(parents=True, exist_ok=True)
    css = (ROOT / "src/momentum/web/static/app.css").read_text()
    (out / "app.css").write_text(css)
    (out / "suite-tokens.css").write_text((ROOT / "src/momentum/web/static/suite-tokens.css").read_text())
    for path in PAGES:
        resp = site.web.get(path)
        assert resp.status_code == 200, path
        html = re.sub(r'<script\b[^>]*src="[^"]*"[^>]*></script>', "", resp.text)
        html = html.replace('href="/static/app.css"', 'href="app.css"').replace('href="/static/suite-tokens.css"', 'href="suite-tokens.css"').replace(str(site.path), "/home/example")
        html = re.sub(r'(name="csrf_token" value=")[^"]*', r"\1(token)", html)
        (out / f"{NAMES[path]}.html").write_text(html)
    assert len(list(out.glob("*.html"))) == len(PAGES)
