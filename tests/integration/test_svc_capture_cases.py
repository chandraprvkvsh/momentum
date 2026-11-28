"""Capture behaviours: safety, failures, chips, energy, context updates, goals, dependencies, quiet-hour flags."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from svc_helpers import GATED, Env, add_block, all_user_tables, item, json_strings, parse_reply

from momentum import safety
from momentum.db import repo
from momentum.services import capture, proposals

CRISIS_TEXT = "UNIQUECRISIS42 I want to kill myself"
PRIVATE = capture.PRIVATE_NOTICE


def dump_all(env: Env) -> str:
    """Every cell of every table as one string, to prove a piece of text is nowhere in the database."""
    out: list[str] = []
    for table in [*all_user_tables(env.db), "settings"]:
        out.extend(str(tuple(r)) for r in env.db.execute(f"SELECT * FROM {table}"))  # noqa: S608
    return "\n".join(out)


# ------------------------------------------------------------------ input checks


def test_bad_input_is_refused_before_anything_is_stored(env: Env) -> None:
    for text in ("", "   \n ", "x" * 8001):
        with pytest.raises(ValueError, match="capture"):
            env.capture(text)
    with pytest.raises(ValueError, match="source"):
        env.capture("ring the vet", source="fax")
    with pytest.raises(ValueError, match="zone"):
        env.capture("ring the vet", tz="Not/AZone")
    assert env.count("captures") == 0 and env.ctl.requests() == []


# ------------------------------------------------------------------ safety


def test_crisis_text_is_held_with_fixed_copy_and_never_stored(env: Env) -> None:
    out = env.capture(CRISIS_TEXT)
    assert out.status == "safety_hold" and out.proposal_ids == [] and out.batch_id is None
    assert out.message == safety.crisis_copy("US").text
    assert env.chat_requests() == [], "the model is never called for a code-detected crisis"
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and capture.capture_status(row) == "safety_hold"
    assert "UNIQUECRISIS42" not in dump_all(env) and "kill myself" not in dump_all(env)
    assert env.count("proposals") == 0 and all(env.count(t) == 0 for t in GATED)


def test_model_safety_key_gives_the_same_outcome_and_erases_the_stored_text(env: Env) -> None:
    env.reply(parse_reply(safety="crisis"))
    out = env.capture("UNIQUEBENIGN77 ring the vet")
    assert out.status == "safety_hold" and out.proposal_ids == []
    assert out.message == safety.crisis_copy("US").text
    assert "UNIQUEBENIGN77" not in dump_all(env), "the raw text is replaced once the model signals a crisis"
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and capture.capture_status(row) == "safety_hold"
    assert env.count("proposals") == 0 and all(env.count(t) == 0 for t in GATED)


def test_model_crisis_even_with_items_creates_no_proposal(env: Env) -> None:
    env.reply(parse_reply([item()], safety="crisis"))
    out = env.capture("ring the vet")
    assert out.status == "safety_hold" and env.count("proposals") == 0


# ------------------------------------------------------------------ failures and fallbacks


def test_llm_failure_saves_the_text_and_offers_try_again_or_add_manually(env: Env) -> None:
    env.reply({"status": 500}, sticky=True)
    out = env.capture("ring the vet tomorrow")
    assert out.status == "failed" and out.proposal_ids == []
    assert out.message == "Saved. Couldn't structure it. [Try again] [Add manually]"
    assert out.actions == ("Try again", "Add manually")
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and row["status"] == "failed" and row["raw_text"] == "ring the vet tomorrow"
    env.ctl.reset()
    env.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    again = capture.retry_capture(env.db, out.capture_id, env.now, env.llm)
    assert again.status == "proposed" and len(again.proposal_ids) == 1
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and row["status"] == "proposed" and env.count("captures") == 1


def test_invalid_model_output_after_retry_is_a_failed_capture(env: Env) -> None:
    env.ctl.set_mode("invalid_always")
    out = env.capture("ring the vet")
    assert (
        out.status == "failed" and out.message is not None and out.message.startswith("Saved. Couldn't structure it.")
    )
    assert env.count("proposals") == 0


def test_non_english_creates_nothing_and_asks_for_english(env: Env) -> None:
    out = env.capture("recordar llamar al medico manana por la tarde para pedir cita con el doctor")
    assert out.status == "failed" and out.proposal_ids == []
    assert out.message == "This assistant works in English; please rephrase."
    assert env.chat_requests() == []


def test_empty_model_reply_is_done_without_proposals(env: Env) -> None:
    env.reply(parse_reply([]))
    out = env.capture("just thinking out loud")
    assert out.status == "done" and out.proposal_ids == [] and out.batch_id is None
    row = repo.get_capture(env.db, out.capture_id)
    assert row is not None and row["status"] == "done"


def test_untraceable_items_are_reported_not_added(env: Env) -> None:
    env.reply(parse_reply([item("task", "Book flights", "book the flights to Rome"), item()]))
    out = env.capture("ring the vet")
    assert len(out.proposal_ids) == 1
    assert "1 item couldn't be traced to what you said; not added" in out.notices


# ------------------------------------------------------------------ energy


def test_energy_signal_creates_only_a_capacity_proposal(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "energy_signal",
                    "Low energy",
                    "I'm worn out",
                    energy_level="low",
                    period="this_week",
                    # a model that sneaks task fields into an energy signal: the validator strips them
                    estimate_minutes=30,
                )
            ]
        )
    )
    out = env.capture("I'm worn out")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert p.kind == "capacity_change" and p.origin == "energy"
    assert p.payload["cap_factor"] <= 0.7
    assert (p.payload["start_date"], p.payload["end_date"]) == ("2026-11-23", "2026-11-29")  # ISO week of Fri 27 Nov
    env.accept(p.id)
    (override,) = env.rows("capacity_overrides")
    assert override["cap_factor"] <= 0.7 and override["origin_proposal_id"] == p.id
    assert env.count("tasks") == 0 and env.count("reminders") == 0 and env.count("time_blocks") == 0


def test_very_low_energy_today_and_several_signals_make_one_proposal(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item("energy_signal", "Drained", "I'm drained", energy_level="very_low", period="today"),
                item("energy_signal", "Tired", "so tired", energy_level="low", period="today"),
            ]
        )
    )
    out = env.capture("I'm drained, so tired")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert p.kind == "capacity_change" and p.payload["cap_factor"] == 0.5
    assert p.payload["start_date"] == p.payload["end_date"] == "2026-11-27"


# ------------------------------------------------------------------ clarification chips


def test_ambiguous_month_gives_two_date_chips_and_blocks_accept_until_answered(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "task",
                    "Certification",
                    "certification by March",
                    when_text="by March",
                    due={"type": "month", "month": 3, "edge": "unclear"},
                )
            ]
        )
    )
    out = env.capture("certification by March")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    (q,) = [q for q in p.payload["questions"] if q["field"] == "due"]
    assert q["kind"] == "date" and q["blocking"] is True
    assert [c["value"] for c in q["chips"]] == ["2027-02-28", "2027-03-31"]
    assert p.payload.get("due_date") is None
    with pytest.raises(proposals.NeedsAnswer):
        env.accept(p.id)
    assert env.count("tasks") == 0 and not proposals.accept_all_state(env.db, out.batch_id or "").allowed
    answered = capture.answer_chip(env.db, p.id, q["id"], "2027-03-31", now=env.now)
    assert answered.payload["due_date"] == "2027-03-31"
    assert all(x["answered"] for x in answered.payload["questions"] if x["blocking"])
    env.accept(p.id)
    (task,) = env.rows("tasks")
    assert task["due_date"] == "2027-03-31" and task["due_time"] is None


def test_a_chip_value_must_be_one_of_the_offered_chips(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "task",
                    "Certification",
                    "certification by March",
                    when_text="by March",
                    due={"type": "month", "month": 3, "edge": "unclear"},
                )
            ]
        )
    )
    out = env.capture("certification by March")
    p = proposals.list_proposals(env.db, batch_id=out.batch_id)[0]
    with pytest.raises(ValueError, match="chip"):
        capture.answer_chip(env.db, p.id, "due", "2031-01-01", now=env.now)
    with pytest.raises(ValueError, match="question"):
        capture.answer_chip(env.db, p.id, "nope", "2027-03-31", now=env.now)


def test_missing_estimate_offers_minute_chips_and_the_answer_is_saved(env: Env) -> None:
    env.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    out = env.capture("ring the vet")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    (q,) = [q for q in p.payload["questions"] if q["field"] == "estimate"]
    assert [c["value"] for c in q["chips"]] == [15, 30, 60, 120] and q["blocking"] is False
    with pytest.raises(ValueError, match="chip"):
        capture.answer_chip(env.db, p.id, q["id"], 45, now=env.now)
    capture.answer_chip(env.db, p.id, q["id"], 60, now=env.now)
    env.accept(p.id)
    (task,) = env.rows("tasks")
    assert task["estimate_min"] == 60


def test_date_only_reminder_needs_a_part_of_day_chip(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Renew my passport",
                    "renew my passport on Thursday",
                    when_text="on Thursday",
                    when={"type": "weekday", "weekday": "thursday", "which": "this"},
                )
            ]
        )
    )
    out = env.capture("remind me to renew my passport on Thursday")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    (q,) = [q for q in p.payload["questions"] if q["blocking"]]
    assert q["kind"] == "part_of_day" and [c["value"] for c in q["chips"]] == ["morning", "afternoon", "evening"]
    with pytest.raises(proposals.NeedsAnswer):
        env.accept(p.id)
    answered = capture.answer_chip(env.db, p.id, q["id"], "afternoon", now=env.now)
    assert answered.payload["fire_local"] == "2026-12-03T14:00"
    env.accept(p.id)
    assert env.rows("reminders")[0]["fire_local"] == "2026-12-03T14:00"


def test_model_question_about_the_day_becomes_day_chips(env: Env) -> None:
    env.reply(
        parse_reply(
            [item("task", "Clean the garage", "clean the garage sometime")],
            [{"item_index": 0, "field": "when", "question": "Which day?"}],
        )
    )
    out = env.capture("clean the garage sometime")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    (q,) = [q for q in p.payload["questions"] if q["field"] == "when"]
    assert q["kind"] == "date" and q["blocking"] is False and q["chips"][0]["value"] == "2026-11-27"
    capture.answer_chip(env.db, p.id, q["id"], "2026-11-28", now=env.now)
    env.accept(p.id)
    assert env.rows("tasks")[0]["due_date"] == "2026-11-28"


# ------------------------------------------------------------------ conflicts


def test_explicit_reminder_in_quiet_hours_carries_a_conflict_flag(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Take the pill",
                    "take the pill at 11pm",
                    when_text="at 11pm",
                    when={"type": "relative_day", "days": 0, "time": "23:00"},
                )
            ]
        )
    )
    out = env.capture("remind me to take the pill at 11pm")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert [c["kind"] for c in p.conflicts] == ["reminder_in_quiet_hours"]
    assert "quiet hours" in p.conflicts[0]["detail"]
    assert out.accept_all_allowed is False
    env.accept(p.id)  # a warning, not a block: the explicit reminder is still created
    assert env.count("reminders") == 1


def test_a_bare_clock_time_that_has_passed_rolls_to_tomorrow_because_now_is_passed_to_the_parser(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Call Sam",
                    "call Sam at 9am",
                    when_text="at 9am",
                    when={"type": "relative_day", "days": 0, "time": "09:00"},
                )
            ]
        )
    )
    out = env.capture("call Sam at 9am")  # it is 10:00 on the fake clock
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert p.payload["fire_local"] == "2026-11-28T09:00"


def test_a_reminder_outside_quiet_hours_has_no_conflict(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Phone the plumber",
                    "phone the plumber at 3pm",
                    when_text="at 3pm",
                    when={"type": "relative_day", "days": 0, "time": "15:00"},
                )
            ]
        )
    )
    out = env.capture("phone the plumber at 3pm")
    assert proposals.list_proposals(env.db, batch_id=out.batch_id)[0].conflicts == []


# ------------------------------------------------------------------ other item kinds


def test_context_update_items_become_context_update_proposals(env: Env) -> None:
    quote = "Weekday mornings are my sharp hours, afternoons get foggy"
    env.reply(parse_reply([item("context_update", "Sharp on weekday mornings", quote)]))
    out = env.capture(quote)
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert p.kind == "context_update" and p.payload["text"] == quote and p.payload["section"] == "energy"
    assert env.count("context_sections") == 0
    env.accept(p.id)
    (row,) = env.rows("context_sections")
    assert row["section"] == "energy" and quote in row["body"] and row["version"] == 1


def test_a_secret_in_a_context_update_is_never_proposed(env: Env) -> None:
    quote = "the wifi password is hunter2hunter2"
    env.reply(parse_reply([item("context_update", "Wifi", quote)]))
    out = env.capture(quote)
    assert out.proposal_ids == [] and any("private" in n for n in out.notices)
    assert "hunter2hunter2" not in "".join(json_strings([dict(r) for r in env.rows("proposals")]))


def test_a_secret_in_a_task_title_is_never_proposed(env: Env) -> None:
    quote = "remind me the wifi password is hunter2hunter2"
    env.reply(parse_reply([item("task", "Remember the wifi password", quote)]))
    out = env.capture(quote)
    assert out.proposal_ids == [] and PRIVATE in out.notices
    assert env.count("proposals") == 0


def test_notes_are_not_commitments(env: Env) -> None:
    env.reply(parse_reply([item("note", "Standing desks", "look at standing desks someday")]))
    out = env.capture("look at standing desks someday")
    assert out.proposal_ids == [] and out.status == "done"


def test_goal_and_project_proposals_write_goal_and_project_rows(env: Env) -> None:
    text = "I want to finish the pottery course by 20 March, and start the garden project"
    env.reply(
        parse_reply(
            [
                item(
                    "goal",
                    "Finish the pottery course",
                    "I want to finish the pottery course by 20 March",
                    when_text="by 20 March",
                    due={"type": "date", "date": "2027-03-20"},
                ),
                item("project", "Garden project", "start the garden project"),
            ]
        )
    )
    out = env.capture(text)
    goal_p, project_p = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert goal_p.kind == "goal" and goal_p.payload["target_date"] == "2027-03-20"
    for p in (goal_p, project_p):
        env.accept(p.id)
    (goal,) = env.rows("goals")
    (project,) = env.rows("projects")
    assert goal["statement"] == "Finish the pottery course" and goal["target_date"] == "2027-03-20"
    assert goal["origin_proposal_id"] == goal_p.id and project["origin_proposal_id"] == project_p.id
    assert proposals.unconfirmed_llm_rows(env.db) == 0


def test_dependency_edge_is_written_when_both_ends_are_accepted_in_any_order(env: Env) -> None:
    text = "submit the grant by 15 December, need the budget from Sam first"
    reply = parse_reply(
        [
            item(
                "task",
                "Submit the grant",
                "submit the grant by 15 December",
                when_text="by 15 December",
                due={"type": "date", "date": "2026-12-15"},
                depends_on_quote="need the budget from Sam first",
            ),
            item("task", "Get the budget from Sam", "need the budget from Sam first"),
        ]
    )
    env.reply(reply)
    out = env.capture(text)
    grant_p, budget_p = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert grant_p.payload["depends_on_proposal_id"] == budget_p.id
    env.accept(grant_p.id)
    assert env.count("task_deps") == 0, "no edge until the prerequisite exists"
    env.accept(budget_p.id)
    grant = repo.list_rows(env.db, "tasks", where={"origin_proposal_id": grant_p.id})[0]
    budget = repo.list_rows(env.db, "tasks", where={"origin_proposal_id": budget_p.id})[0]
    edges = [tuple(r) for r in env.db.execute("SELECT task_id, depends_on_id FROM task_deps")]
    assert edges == [(grant["id"], budget["id"])]


def test_no_dependency_edge_when_the_prerequisite_is_rejected(env: Env) -> None:
    text = "submit the grant by 15 December, need the budget from Sam first"
    env.reply(
        parse_reply(
            [
                item(
                    "task",
                    "Submit the grant",
                    "submit the grant by 15 December",
                    when_text="by 15 December",
                    due={"type": "date", "date": "2026-12-15"},
                    depends_on_quote="need the budget from Sam first",
                ),
                item("task", "Get the budget from Sam", "need the budget from Sam first"),
            ]
        )
    )
    out = env.capture(text)
    grant_p, budget_p = proposals.list_proposals(env.db, batch_id=out.batch_id)
    proposals.reject(env.db, budget_p.id, now=env.now)
    env.accept(grant_p.id)
    assert env.count("task_deps") == 0 and env.count("tasks") == 1


def test_recurring_reminder_creates_a_recurrence_and_a_reminder_for_the_daemon(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Water the plants",
                    "water the plants every day at 7am",
                    when_text="at 7am",
                    recurrence={"freq": "daily", "time": "07:00"},
                )
            ]
        )
    )
    out = env.capture("water the plants every day at 7am")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert (
        p.payload["recurrence"]["rrule"] == "FREQ=DAILY"
        and p.payload["recurrence"]["dtstart_local"] == "2026-11-27T07:00"
    )
    env.accept(p.id)
    (rec,) = env.rows("recurrences")
    (rem,) = env.rows("reminders")
    assert rec["rrule"] == "FREQ=DAILY" and rec["time_mode"] == "floating"
    assert rem["recurrence_id"] == rec["id"] and rem["fire_local"] is None and rem["origin_proposal_id"] == p.id


def test_the_31st_gets_a_warning_with_a_last_day_suggestion(env: Env) -> None:
    env.reply(
        parse_reply(
            [
                item(
                    "task",
                    "Back up photos",
                    "back up photos on the 31st of every month",
                    recurrence={"freq": "monthly", "bymonthday": 31},
                )
            ]
        )
    )
    out = env.capture("back up photos on the 31st of every month")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    (warning,) = p.payload["recurrence"]["warnings"]
    assert warning["code"] == "month_day_may_skip" and warning["suggestion"] == "FREQ=MONTHLY;BYMONTHDAY=-1"


def test_dependency_without_an_item_becomes_a_prerequisite_proposal(env: Env) -> None:
    """live-w1 S18: one item with depends_on_quote and no item for the prerequisite used to lose the dependency."""
    text = "submit the grant by 15 December, need the budget from Sam first"
    env.reply(
        parse_reply(
            [
                item(
                    "task",
                    "Submit the grant",
                    text,
                    when_text="by 15 December",
                    due={"type": "date", "date": "2026-12-15"},
                    depends_on_quote="need the budget from Sam first",
                )
            ]
        )
    )
    out = env.capture(text)
    grant_p, budget_p = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert budget_p.payload["title"] == "Get the budget from Sam"
    assert grant_p.payload["depends_on_proposal_id"] == budget_p.id


def test_dependency_that_cannot_get_an_item_is_flagged_not_dropped(env: Env) -> None:
    """When the item cap leaves no room for the prerequisite, the person is told it is waiting on something."""
    text = "ship the kit by 15 December, need the budget from Sam first. "
    text += " ".join(f"do thing {n}." for n in range(7))
    items = [
        item(
            "task",
            "Ship the kit",
            "ship the kit by 15 December, need the budget from Sam first",
            when_text="by 15 December",
            due={"type": "date", "date": "2026-12-15"},
            depends_on_quote="need the budget from Sam first",
        )
    ] + [item("task", f"Do thing {n}", f"do thing {n}") for n in range(7)]
    env.reply(parse_reply(items))
    out = env.capture(text)
    first = proposals.list_proposals(env.db, batch_id=out.batch_id)[0]
    flagged = [c for c in first.conflicts if c["kind"] == "dependency_unlinked"]
    assert len(flagged) == 1 and "need the budget from Sam first" in flagged[0]["detail"]


def _school_run(env: Env) -> int:
    return add_block(
        env.db,
        None,
        datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 1, 15, 45, tzinfo=UTC),
        title="School run",
        kind="fixed",
        pinned=1,
    )


def test_an_appointment_inside_a_fixed_block_is_flagged_with_the_block(env: Env) -> None:
    """live-w1 S04: "dentist Tuesday at 3:30" sat inside the 15:00-15:45 school run and nothing said so."""
    block_id = _school_run(env)
    when = {"type": "weekday", "weekday": "tuesday", "which": "this", "time": "15:30"}
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Dentist for Mia",
                    "dentist for Mia Tuesday at 3:30",
                    when_text="Tuesday at 3:30",
                    when=when,
                )
            ]
        )
    )
    out = env.capture("dentist for Mia Tuesday at 3:30")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    flagged = [c for c in p.conflicts if c["kind"] == "fixed_block"]
    assert len(flagged) == 1 and flagged[0]["ids"] == [block_id]
    assert "School run" in flagged[0]["detail"] and "15:00" in flagged[0]["detail"]
    assert p.status == "proposed" and env.count("reminders") == 0, "flagged, never blocked or moved"


def test_a_time_outside_every_fixed_block_is_not_flagged(env: Env) -> None:
    _school_run(env)
    when = {"type": "weekday", "weekday": "tuesday", "which": "this", "time": "16:00"}
    env.reply(
        parse_reply(
            [item("task", "Dentist for Mia", "dentist for Mia Tuesday at 4", when_text="Tuesday at 4", when=when)]
        )
    )
    out = env.capture("dentist for Mia Tuesday at 4")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert [c for c in p.conflicts if c["kind"] == "fixed_block"] == []


def test_a_task_with_a_time_inside_a_fixed_block_is_flagged_too(env: Env) -> None:
    _school_run(env)
    when = {"type": "weekday", "weekday": "tuesday", "which": "this", "time": "15:30"}
    env.reply(
        parse_reply(
            [item("task", "Dentist for Mia", "dentist for Mia Tuesday at 3:30", when_text="Tuesday at 3:30", when=when)]
        )
    )
    out = env.capture("dentist for Mia Tuesday at 3:30")
    (p,) = proposals.list_proposals(env.db, batch_id=out.batch_id)
    assert [c["kind"] for c in p.conflicts].count("fixed_block") == 1
