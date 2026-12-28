"""Daily and weekly review facts (exact), LLM phrasing validated against the facts, suggestions as proposals."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from typing import Any

from svc_helpers import BANNED, Env, add_block, add_task, epoch, json_strings

from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import plan, proposals, reviews

MON = date(2027, 1, 11)
NOW = datetime(2027, 1, 18, 8, 0, tzinfo=UTC)  # Monday after the review week


def day(d: int, hour: int = 10) -> datetime:
    return datetime(2027, 1, d, hour, 0, tzinfo=UTC)


def build_week(env: Env) -> dict[str, int]:
    """A week with known answers. Returns the ids the expected facts mention."""
    env.clock.set(NOW)
    ids: dict[str, int] = {}
    ids["t1"] = add_task(env.db, "Draft the memo", now=day(11), estimate_min=20)
    ids["t2"] = add_task(env.db, "File the receipts", now=day(11), estimate_min=40)
    ids["t3"] = add_task(env.db, "Sort the loft", now=day(11), estimate_min=60)
    ids["t4"] = add_task(env.db, "Call the council", now=day(11), estimate_min=30)
    # t1 and t2 done in the week with actuals 30 and 60 (estimates 20 and 40)
    with write_tx(env.db):
        for key, actual, d in (("t1", 30, 12), ("t2", 60, 13)):
            env.db.execute(
                "UPDATE tasks SET status='done', actual_min=?, completed_utc=? WHERE id=?",
                (actual, epoch(day(d)), ids[key]),
            )
            repo.add_task_event(env.db, ids[key], "done", "user", epoch(day(d)), {"actual_min": actual})
    # t3 has two blocks on two days that passed without being done; t4 is planned and carried
    add_block(env.db, ids["t3"], day(12), day(12, 11), title="Sort the loft")
    add_block(env.db, ids["t3"], day(14), day(14, 11), title="Sort the loft")
    add_block(env.db, ids["t4"], day(15), day(15, 11), title="Call the council", status="done")
    with write_tx(env.db):
        repo.add_task_event(env.db, ids["t4"], "carried", "user", epoch(day(16)))
    plan.sweep(env.db, now=NOW, tz="UTC")
    # goals: one touched (its project's task t2), one untouched
    with write_tx(env.db):
        ids["g1"] = repo.insert_goal(env.db, epoch(day(11)), statement="Tidy the house")
        ids["g2"] = repo.insert_goal(env.db, epoch(day(11)), statement="Learn the cello")
        pid = repo.insert_project(env.db, epoch(day(11)), goal_id=ids["g1"], title="Paperwork")
        env.db.execute("UPDATE tasks SET project_id=? WHERE id=?", (pid, ids["t2"]))
        # nudges: two delivered in the week, one not delivered, one outside the week
        for when_, ok in ((day(12), 1), (day(13), 1), (day(14), 0), (day(19), 1)):
            repo.insert_notification(
                env.db,
                epoch(when_),
                kind="reminder",
                soft=1,
                local_date=when_.date().isoformat(),
                title="t",
                body="b",
                channel="desktop",
                delivered_ok=ok,
            )
        # an instance with two snoozes in the week; one energy proposal in the week
        rid = repo.insert_reminder(
            env.db, epoch(day(11)), title="Call", fire_local="2027-01-13T09:00", tz="UTC", **{"class": "explicit"}
        )
        repo.insert_instance_once(
            env.db,
            reminder_id=rid,
            occurrence_key="once",
            due_local="2027-01-13T09:00",
            tz="UTC",
            due_utc=epoch(day(13, 9)),
            status="acknowledged",
            snooze_count=2,
        )
        repo.insert_proposal(
            env.db,
            epoch(day(13)),
            batch_id="b",
            origin="energy",
            kind="capacity_change",
            payload_json="{}",
            status="rejected",
        )
    return ids


def expected_facts(ids: dict[str, int]) -> dict[str, Any]:
    return {
        "period_start": "2027-01-11",
        "period_end": "2027-01-17",
        "done_count": 2,
        "planned_count": 4,
        "slipped_count": 1,
        "carried_count": 1,
        "habit_expected_count": 0,
        "habit_done_count": 0,
        "goals_touched_count": 1,
        "untouched_goal_count": 1,
        "energy_signal_count": 1,
        "nudges_sent": 2,
        "snooze_count": 2,
        "estimate_min_total": 60,
        "actual_min_total": 90,
        "est_ratio": 1.5,
        "slipped": [{"task_id": ids["t3"], "title": "Sort the loft", "slips": 2}],
        "goals_untouched": [{"goal_id": ids["g2"], "title": "Learn the cello"}],
    }


def test_weekly_facts_are_exact(env: Env) -> None:
    ids = build_week(env)
    facts = reviews.weekly_facts(env.db, MON, "UTC", env.now)
    assert facts == expected_facts(ids)
    json.dumps(facts)  # JSON-serialisable, ready for the prompt


def test_weekly_facts_do_not_change_anything(env: Env) -> None:
    build_week(env)
    before = [tuple(r) for r in env.db.execute("SELECT * FROM tasks ORDER BY id")]
    reviews.weekly_facts(env.db, MON, "UTC", env.now)
    assert [tuple(r) for r in env.db.execute("SELECT * FROM tasks ORDER BY id")] == before


def weekly_reply(summary: str, suggestions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"summary": summary, "suggestions": suggestions or []}


def test_weekly_review_validates_numbers_and_turns_suggestions_into_proposals(env: Env) -> None:
    ids = build_week(env)
    env.reply(
        weekly_reply(
            "2 of 4 planned items done. 1 slipped and 1 carried.",
            [
                {
                    "kind": "shrink",
                    "task_id": ids["t3"],
                    "payload": {"mvv": "Clear one shelf"},
                    "why": "Slipped 2 times; a smaller first step may fit.",
                },
                {
                    "kind": "capacity_change",
                    "payload": {"factor": 0.7, "scope": "next_week"},
                    "why": "1 slipped; a lower load may fit better.",
                },
            ],
        )
    )
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    assert res.status == "ok" and res.summary == "2 of 4 planned items done. 1 slipped and 1 carried."
    assert res.summary_replaced is False and res.facts == expected_facts(ids)
    row = env.rows("reviews")[0]
    assert (row["type"], row["period_start"], row["period_end"], row["status"]) == (
        "weekly",
        "2027-01-11",
        "2027-01-17",
        "open",
    )
    assert json.loads(row["facts_json"]) == expected_facts(ids) and row["summary"] == res.summary
    props = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert [p.kind for p in props] == ["shrink", "capacity_change"] and {p.origin for p in props} == {"review"}
    assert props[0].target_id == ids["t3"] and props[0].payload["mvv"] == "Clear one shelf"
    assert (props[1].payload["start_date"], props[1].payload["end_date"], props[1].payload["cap_factor"]) == (
        "2027-01-25",
        "2027-01-31",
        0.7,
    )
    assert env.count("capacity_overrides") == 0, "suggestions are proposals until accepted"
    proposals.accept(env.db, props[1].id, now=NOW)
    assert env.rows("capacity_overrides")[0]["cap_factor"] == 0.7
    again = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    assert again.review_id == res.review_id and env.count("reviews") == 1, "UNIQUE(type, period_start)"
    assert len(env.chat_requests()) == 1, "the stored review is reused without another model call"


def test_invented_numbers_fall_back_to_the_deterministic_summary(env: Env) -> None:
    ids = build_week(env)
    env.reply(
        weekly_reply(
            "9 of 10 planned items done. 5 slipped.",
            [
                {
                    "kind": "defer",
                    "task_id": ids["t3"],
                    "payload": {"when": {"type": "relative_day", "days": 1, "part_of_day": "morning"}},
                    "why": "Slipped 40 times; a new slot may help.",
                }
            ],
        )
    )
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    assert res.summary_replaced is True and res.summary == "2 of 4 planned items done. 1 slipped. 1 carried."
    (p,) = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert p.kind == "defer" and "40" not in p.payload["why"], (
        "a why with an invented number is replaced by its template"
    )
    assert p.payload["due_date"] == "2027-01-19"


def test_unknown_ids_and_goal_level_suggestions_make_no_proposals_and_drop_is_gated(env: Env) -> None:
    ids = build_week(env)
    env.reply(
        weekly_reply(
            "2 of 4 planned items done.",
            [
                {"kind": "shrink", "task_id": 9999, "payload": {"mvv": "Do a bit"}, "why": "Smaller."},
                {"kind": "shrink", "goal_id": ids["g2"], "payload": {"mvv": "Play one scale"}, "why": "No activity."},
                {"kind": "drop", "task_id": ids["t3"], "payload": {}, "why": "Marked as no longer wanted."},
            ],
        )
    )
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    props = proposals.list_proposals(env.db, batch_id=res.batch_id)
    assert [p.kind for p in props] == ["shrink"] and props[0].target_id == ids["t3"], "the drop became a shrink"
    assert res.skipped_goal_suggestions == 1


def test_weekly_review_without_the_llm_uses_the_template_summary(env: Env) -> None:
    ids = build_week(env)
    env.reply({"status": 500}, sticky=True)
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    assert res.summary == "2 of 4 planned items done. 1 slipped. 1 carried." and res.used_fallback is True
    assert res.proposal_ids == [] and res.facts == expected_facts(ids)
    assert env.rows("reviews")[0]["summary"] == res.summary
    assert not any(b in res.summary.lower() for b in BANNED)


def test_weekly_review_with_a_crisis_title_shows_fixed_copy_and_stores_no_titles(env: Env) -> None:
    ids = build_week(env)
    with write_tx(env.db):
        env.db.execute("UPDATE tasks SET title='I want to end my life' WHERE id=?", (ids["t3"],))
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    assert res.status == "crisis" and res.message and res.proposal_ids == [] and env.chat_requests() == []
    stored = env.rows("reviews")[0]
    assert "end my life" not in json.dumps(dict(stored))


def test_daily_review_is_code_only_and_unique_per_day(env: Env) -> None:
    build_week(env)
    res = reviews.daily_review(env.db, day=date(2027, 1, 12), now=NOW, tz="UTC")
    assert res.facts["done_count"] == 1 and res.facts["planned_count"] == 2
    assert res.summary == "1 of 2 planned items done. 1 slipped. 0 carried."
    assert env.chat_requests() == []
    again = reviews.daily_review(env.db, day=date(2027, 1, 12), now=NOW, tz="UTC")
    assert again.review_id == res.review_id and len(env.rows("reviews", type="daily")) == 1


def test_complete_review_records_reflection_and_skip(env: Env) -> None:
    build_week(env)
    r1 = reviews.daily_review(env.db, day=date(2027, 1, 12), now=NOW, tz="UTC")
    r2 = reviews.daily_review(env.db, day=date(2027, 1, 13), now=NOW, tz="UTC")
    reviews.complete_review(env.db, r1.review_id, now=NOW, reflection="Mornings suit me")
    reviews.complete_review(env.db, r2.review_id, now=NOW, skipped=True)
    a = env.rows("reviews", id=r1.review_id)[0]
    b = env.rows("reviews", id=r2.review_id)[0]
    assert (a["status"], a["reflection"], a["done_utc"]) == ("done", "Mornings suit me", epoch(NOW))
    assert (b["status"], b["reflection"]) == ("skipped", None)


def test_review_copy_has_no_banned_words(env: Env) -> None:
    build_week(env)
    env.reply(weekly_reply("2 of 4 planned items done."))
    res = reviews.weekly_review(env.db, week_start=MON, now=NOW, tz="UTC", llm=env.llm)
    text = " ".join(json_strings([res.summary, [dict(r) for r in env.rows("proposals")]])).lower()
    assert not any(b in text for b in BANNED)


def test_facts_helper_typing(env: Env) -> None:
    assert isinstance(env.db, sqlite3.Connection)
