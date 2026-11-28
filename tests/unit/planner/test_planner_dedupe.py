from __future__ import annotations

from datetime import date

from momentum.planner import dedupe as dd

THU = date(2027, 2, 4)
ACTIVE = [
    dd.ActiveTitle(1, "Call landlord Thursday", THU),
    dd.ActiveTitle(2, "Buy groceries"),
    dd.ActiveTitle(3, "Write the quarterly report for finance", date(2027, 2, 10)),
]


def test_normalise_folds_case_punctuation_stopwords_and_stems() -> None:
    assert dd.normalise("Calling the Landlord!!") == dd.normalise("call landlord")
    assert dd.normalise("Mia's dentist, 3:30") == dd.normalise("mia dentist 3 30")
    assert dd.normalise("Invoices") == dd.normalise("invoice")
    assert dd.normalise("scheduled") == dd.normalise("schedule")
    assert dd.normalise("running") == dd.normalise("runs")
    assert dd.normalise("the to a") == frozenset()


def test_scenario_27_duplicate_flagged_with_default_skip() -> None:
    match = dd.find_duplicate("call landlord Thursday", THU, ACTIVE)
    assert match is not None
    assert match.dedupe_of_task_id == 1 and match.default_action == "skip" and match.score == 1.0


def test_threshold_exactly_point_six_matches_and_below_does_not() -> None:
    active = [dd.ActiveTitle(9, "alpha beta gamma delta")]
    hit = dd.find_duplicate("alpha beta gamma epsilon", None, active)  # 3 of 5 = 0.6
    assert hit is not None and hit.rule == "title" and hit.score == 0.6
    # 5 of 9 = 0.556: no match without a shared due date
    far = [dd.ActiveTitle(9, "a1 b2 c3 d4 e5 f6 g7")]
    assert dd.find_duplicate("a1 b2 c3 d4 e5 h8 i9", None, far) is None


def test_same_due_date_lowers_threshold_to_point_four() -> None:
    active = [dd.ActiveTitle(5, "alpha beta gamma delta", THU)]
    title = "alpha beta epsilon"  # 2 of 5 = 0.4
    assert dd.find_duplicate(title, None, active) is None
    assert dd.find_duplicate(title, date(2027, 2, 5), active) is None  # different due date
    hit = dd.find_duplicate(title, THU, active)
    assert hit is not None and hit.rule == "same_due_date" and hit.score == 0.4
    assert dd.find_duplicate("alpha zeta eta theta", THU, active) is None  # 1 of 7, below 0.4


def test_unrelated_and_empty_titles_do_not_match() -> None:
    assert dd.find_duplicate("book flights to Berlin", THU, ACTIVE) is None
    assert dd.find_duplicate("the a to", None, ACTIVE) is None
    assert dd.find_duplicate("call landlord", None, []) is None


def test_best_match_wins_and_ties_go_to_lowest_id() -> None:
    active = [dd.ActiveTitle(7, "pay rent today"), dd.ActiveTitle(4, "pay rent"), dd.ActiveTitle(2, "pay rent")]
    hit = dd.find_duplicate("pay rent", None, active)
    assert hit is not None and hit.dedupe_of_task_id == 2 and hit.score == 1.0


# ------------------------------------------------------------------ reminders (S27, model proposes reminders)

AT = "2027-02-04T09:00"


def test_reminder_with_same_title_and_same_time_is_a_duplicate() -> None:
    other = [dd.ActiveReminder(7, "Call landlord", AT)]
    match = dd.find_duplicate_reminder("Call the landlord", AT, other)
    assert match is not None and match.reminder_id == 7 and match.default_action == "skip"


def test_reminder_with_same_title_but_another_time_or_day_is_not_a_duplicate() -> None:
    other = [dd.ActiveReminder(7, "Call landlord", AT)]
    assert dd.find_duplicate_reminder("Call landlord", "2027-02-04T15:00", other) is None
    assert dd.find_duplicate_reminder("Call landlord", "2027-02-05T09:00", other) is None


def test_a_date_only_reminder_matches_the_same_day_and_a_different_title_never_matches() -> None:
    other = [dd.ActiveReminder(7, "Call landlord", AT)]
    assert dd.find_duplicate_reminder("Call landlord", "2027-02-04", other) is not None
    assert dd.find_duplicate_reminder("Buy groceries", AT, other) is None
    assert dd.find_duplicate_reminder("Call landlord", None, other) is None


def test_recurring_reminders_match_on_the_same_rule_and_time_only() -> None:
    other = [dd.ActiveReminder(3, "Stretch", "rec:FREQ=DAILY|07:00")]
    assert dd.find_duplicate_reminder("Stretch", "rec:FREQ=DAILY|07:00", other) is not None
    assert dd.find_duplicate_reminder("Stretch", "rec:FREQ=DAILY|08:00", other) is None
    assert dd.find_duplicate_reminder("Stretch", AT, other) is None


def test_same_batch_reminders_have_no_id() -> None:
    match = dd.find_duplicate_reminder("Call landlord", AT, [dd.ActiveReminder(None, "Call landlord", AT)])
    assert match is not None and match.reminder_id is None
