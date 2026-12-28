"""P9: the focus score and reason codes (pure functions), the cap, the order rules and the model reorder guard."""

from __future__ import annotations

from datetime import date, timedelta

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from momentum.planner import focus as fc
from momentum.planner.focus import FocusTask

TODAY = date(2026, 11, 27)


def rank(
    tasks: list[FocusTask], *, cap: int = 300, committed: int = 0, buffer: float = 1.0, **kw: object
) -> fc.FocusList:
    return fc.rank(tasks, today=TODAY, cap_min=cap, committed_min=committed, buffer=buffer, **kw)  # type: ignore[arg-type]


def only(task: FocusTask) -> fc.FocusItem:
    out = rank([task])
    assert len(out.ranked) == 1
    return out.ranked[0]


def codes(item: fc.FocusItem) -> list[str]:
    return [r.code for r in item.reasons]


def points(item: fc.FocusItem) -> dict[str, int]:
    return {r.code: r.points for r in item.reasons}


# ------------------------------------------------------------------ one test per reason code


def test_due_soon_weights_by_local_day() -> None:
    for offset, pts in ((0, 40), (1, 30), (2, 20)):
        item = only(FocusTask(1, "x", priority=3, due_date=TODAY + timedelta(days=offset)))
        assert points(item) == {"due_soon": pts}, offset
        assert item.score == pts
        assert dict(item.reasons[0].facts)["days"] == offset
    assert codes(only(FocusTask(1, "x", priority=3, due_date=TODAY + timedelta(days=3)))) == []


def test_a_task_already_past_its_date_counts_as_due_today_without_shame_words() -> None:
    item = only(FocusTask(1, "x", priority=3, due_date=TODAY - timedelta(days=4)))
    assert points(item) == {"due_soon": 40}
    assert dict(item.reasons[0].facts)["days"] == -4
    assert "overdue" not in fc.reason_text(item.reasons[0]).lower()


def test_infeasible_soon_is_35() -> None:
    item = only(FocusTask(1, "x", priority=3, infeasible=True))
    assert points(item) == {"infeasible_soon": 35}


def test_unblocks_is_10_per_dependent_capped_at_30() -> None:
    got = [points(only(FocusTask(1, "x", priority=3, dependents=n))).get("unblocks", 0) for n in (0, 1, 2, 3, 4, 9)]
    assert got == [0, 10, 20, 30, 30, 30]
    assert dict(only(FocusTask(1, "x", priority=3, dependents=2)).reasons[0].facts)["count"] == 2


def test_goal_link_is_10_plus_10_when_the_goal_is_untouched_14_days() -> None:
    assert points(only(FocusTask(1, "x", priority=3, has_goal=True))) == {"goal_link": 10}
    assert points(only(FocusTask(1, "x", priority=3, has_goal=True, goal_untouched_days=13))) == {"goal_link": 10}
    item = only(FocusTask(1, "x", priority=3, has_goal=True, goal_untouched_days=14))
    assert points(item) == {"goal_link": 20} and dict(item.reasons[0].facts)["untouched_days"] == 14
    assert codes(only(FocusTask(1, "x", priority=3, has_goal=False, goal_untouched_days=40))) == []


def test_carried_needs_two_slips_and_is_10() -> None:
    assert codes(only(FocusTask(1, "x", priority=3, slip_count=1))) == []
    item = only(FocusTask(1, "x", priority=3, slip_count=2))
    assert points(item) == {"carried": 10} and dict(item.reasons[0].facts)["times"] == 2


def test_priority_is_20_10_0() -> None:
    assert points(only(FocusTask(1, "x", priority=1))) == {"priority": 20}
    assert points(only(FocusTask(1, "x", priority=2))) == {"priority": 10}
    assert codes(only(FocusTask(1, "x", priority=3))) == []


def test_waiting_on_prereq_is_excluded_from_every_list() -> None:
    out = rank([FocusTask(1, "blocked", priority=1, due_date=TODAY, unmet_deps=1), FocusTask(2, "free", priority=3)])
    assert [i.task_id for i in out.ranked] == [2]
    assert [i.task_id for i in out.shown] == [2]
    assert out.waiting == (1,)


def test_pinned_blocks_come_first_and_are_not_scored() -> None:
    out = rank(
        [
            FocusTask(1, "scored high", priority=1, due_date=TODAY),
            FocusTask(2, "pinned low", priority=3, pinned_start_utc=2000, pinned_minutes=30),
            FocusTask(3, "pinned earlier", priority=3, pinned_start_utc=1000, pinned_minutes=45),
        ],
        committed=75,
    )
    assert [i.task_id for i in out.shown] == [3, 2, 1]
    assert [i.task_id for i in out.pinned] == [3, 2]
    assert all(i.pinned and i.score == 0 and codes(i) == ["pinned"] for i in out.pinned)
    assert [i.task_id for i in out.ranked] == [1]


# ------------------------------------------------------------------ exact scoring and ordering


def test_all_codes_add_up_exactly() -> None:
    item = only(
        FocusTask(
            7,
            "everything",
            priority=1,
            due_date=TODAY + timedelta(days=1),
            infeasible=True,
            dependents=2,
            has_goal=True,
            goal_untouched_days=21,
            slip_count=3,
        )
    )
    assert codes(item) == ["due_soon", "infeasible_soon", "unblocks", "goal_link", "carried", "priority"]
    assert points(item) == {
        "due_soon": 30,
        "infeasible_soon": 35,
        "unblocks": 20,
        "goal_link": 20,
        "carried": 10,
        "priority": 20,
    }
    assert item.score == 135


def test_order_is_score_then_due_then_created_then_id() -> None:
    d = TODAY + timedelta(days=9)
    out = rank(
        [
            FocusTask(4, "same, later created", priority=2, due_date=d, created_utc=50),
            FocusTask(3, "same, earlier due", priority=2, due_date=d - timedelta(days=1), created_utc=90),
            FocusTask(2, "same, no due", priority=2, created_utc=1),
            FocusTask(1, "same, earlier created", priority=2, due_date=d, created_utc=10),
            FocusTask(5, "same, same created, higher id", priority=2, due_date=d, created_utc=10),
        ]
    )
    assert [i.task_id for i in out.ranked] == [3, 1, 5, 4, 2]
    assert {i.score for i in out.ranked} == {10}


def test_dependency_prerequisite_ranks_above_its_dependent() -> None:
    """Scenario s36 in pure form: the dependent is waiting, so only the prerequisite can be shown."""
    out = rank(
        [
            FocusTask(1, "write the draft", priority=2, dependents=1),
            FocusTask(2, "send the draft", priority=1, due_date=TODAY, unmet_deps=1),
        ]
    )
    assert [i.task_id for i in out.shown] == [1]
    assert codes(out.shown[0]) == ["unblocks", "priority"]
    assert out.waiting == (2,)


# ------------------------------------------------------------------ list size and the cap


def test_the_list_is_at_most_three() -> None:
    out = rank([FocusTask(i, f"t{i}", priority=2, created_utc=i) for i in range(1, 9)])
    assert [i.task_id for i in out.shown] == [1, 2, 3]
    assert len(out.ranked) == 8 and len(out.pool) == 5


def test_pinned_count_toward_the_three() -> None:
    tasks = [FocusTask(i, f"p{i}", pinned_start_utc=i, pinned_minutes=10) for i in range(1, 5)]
    tasks += [FocusTask(9, "scored", priority=1)]
    out = rank(tasks, committed=40)
    assert [i.task_id for i in out.shown] == [1, 2, 3]


def test_the_remaining_cap_limits_the_list() -> None:
    tasks = [FocusTask(i, f"t{i}", priority=2, estimate_min=30, created_utc=i) for i in (1, 2, 3)]
    out = rank(tasks, cap=100, committed=40)  # 60 left: two 30 min items fit
    assert [i.task_id for i in out.shown] == [1, 2] and out.remaining_min == 60
    assert sum(i.need_min for i in out.shown if not i.pinned) <= out.remaining_min


def test_an_item_that_does_not_fit_is_skipped_but_a_smaller_one_still_shows() -> None:
    out = rank(
        [
            FocusTask(1, "big", priority=1, estimate_min=80),
            FocusTask(2, "small", priority=2, estimate_min=20),
        ],
        cap=100,
        committed=40,
    )
    assert [i.task_id for i in out.shown] == [2]


def test_the_buffer_is_applied_to_the_need() -> None:
    out = rank([FocusTask(1, "x", estimate_min=30)], buffer=1.3)
    assert out.shown[0].need_min == 39


def test_nothing_is_shown_when_the_day_is_already_at_the_cap() -> None:
    out = rank([FocusTask(1, "x", priority=1, due_date=TODAY)], cap=60, committed=60)
    assert out.shown == () and out.remaining_min == 0


# ------------------------------------------------------------------ the model may only reorder inside the code's top 5


def six() -> fc.FocusList:
    return rank(
        [FocusTask(i, f"t{i}", priority=2, due_date=TODAY + timedelta(days=i + 3), created_utc=i) for i in range(1, 7)]
    )


def test_reorder_moves_items_inside_the_pool() -> None:
    out = six()
    assert [i.task_id for i in out.pool] == [1, 2, 3, 4, 5]
    assert [i.task_id for i in fc.reorder(out, [5, 2])] == [5, 2, 1]


def test_reorder_ignores_ids_outside_the_top_five_and_unknown_ids() -> None:
    out = six()
    assert [i.task_id for i in fc.reorder(out, [6, 99])] == [1, 2, 3]
    assert [i.task_id for i in fc.reorder(out, [6, 4, 99, 4])] == [4, 1, 2]


def test_reorder_never_unpins_and_never_adds_a_waiting_item() -> None:
    out = rank(
        [
            FocusTask(1, "pin", pinned_start_utc=1, pinned_minutes=30),
            FocusTask(2, "a", priority=1),
            FocusTask(3, "b", priority=2),
            FocusTask(4, "waits", priority=1, unmet_deps=1),
        ],
        committed=30,
    )
    assert [i.task_id for i in fc.reorder(out, [3, 4, 1])] == [1, 3, 2]


def test_reorder_still_respects_the_cap() -> None:
    out = rank(
        [FocusTask(1, "a", priority=1, estimate_min=50), FocusTask(2, "b", priority=2, estimate_min=50)],
        cap=100,
        committed=0,
    )
    assert [i.task_id for i in fc.reorder(out, [2, 1])] == [2, 1]
    small = rank(
        [FocusTask(1, "a", priority=1, estimate_min=50), FocusTask(2, "b", priority=2, estimate_min=50)],
        cap=60,
        committed=0,
    )
    assert [i.task_id for i in fc.reorder(small, [2, 1])] == [2]


# ------------------------------------------------------------------ reasons are text built from codes


def test_reason_texts_are_built_from_the_codes_and_numbers() -> None:
    item = only(
        FocusTask(
            1,
            "x",
            priority=1,
            due_date=TODAY + timedelta(days=1),
            infeasible=True,
            dependents=2,
            has_goal=True,
            goal_untouched_days=21,
            slip_count=3,
        )
    )
    assert [fc.reason_text(r) for r in item.reasons] == [
        "due tomorrow",
        "may not fit before its date",
        "unblocks 2",
        "goal untouched 3 weeks",
        "carried 3 times",
        "high priority",
    ]
    today_item = only(FocusTask(1, "x", priority=2, due_date=TODAY))
    assert [fc.reason_text(r) for r in today_item.reasons] == ["due today", "normal priority"]
    assert fc.reason_text(only(FocusTask(1, "x", priority=3, has_goal=True)).reasons[0]) == "part of a goal"
    in_two = only(FocusTask(1, "x", priority=3, due_date=TODAY + timedelta(days=2)))
    assert fc.reason_text(in_two.reasons[0]) == "due in 2 days"


def test_custom_weights_change_the_order_but_not_the_codes() -> None:
    tasks = [FocusTask(1, "due", priority=3, due_date=TODAY), FocusTask(2, "high", priority=1)]
    assert [i.task_id for i in rank(tasks).ranked] == [1, 2]
    heavy = {**fc.DEFAULT_WEIGHTS, "priority_1": 90}
    out = rank(tasks, weights=heavy)
    assert [i.task_id for i in out.ranked] == [2, 1]
    assert codes(out.ranked[0]) == ["priority"]


# ------------------------------------------------------------------ properties


@st.composite
def task_lists(draw: st.DrawFn) -> list[FocusTask]:
    out: list[FocusTask] = []
    for i in range(1, draw(st.integers(0, 12)) + 1):
        pinned = draw(st.sampled_from([False, False, False, True]))
        out.append(
            FocusTask(
                id=i,
                title=f"t{i}",
                priority=draw(st.integers(1, 3)),
                due_date=draw(st.one_of(st.none(), st.integers(-3, 6).map(lambda n: TODAY + timedelta(days=n)))),
                estimate_min=draw(st.integers(5, 240)),
                created_utc=draw(st.integers(0, 20)),
                has_goal=draw(st.booleans()),
                goal_untouched_days=draw(st.one_of(st.none(), st.integers(0, 60))),
                slip_count=draw(st.integers(0, 5)),
                unmet_deps=draw(st.sampled_from([0, 0, 0, 1, 2])),
                dependents=draw(st.integers(0, 5)),
                infeasible=draw(st.booleans()),
                pinned_start_utc=draw(st.integers(0, 10_000)) if pinned else None,
                pinned_minutes=draw(st.integers(5, 90)) if pinned else None,
            )
        )
    return out


PROP = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@PROP
@given(tasks=task_lists(), cap=st.integers(30, 600), committed=st.integers(0, 700))
def test_property_never_waiting_pinned_first_never_over_three_or_the_cap(
    tasks: list[FocusTask], cap: int, committed: int
) -> None:
    out = rank(tasks, cap=cap, committed=committed, buffer=1.3)
    shown_ids = [i.task_id for i in out.shown]
    waiting = {t.id for t in tasks if t.unmet_deps and t.pinned_minutes is None}
    assert not waiting & set(shown_ids)
    assert not waiting & {i.task_id for i in out.ranked}
    assert len(out.shown) <= 3
    pinned_flags = [i.pinned for i in out.shown]
    assert pinned_flags == sorted(pinned_flags, reverse=True), "a scored item came before a pinned block"
    assert sum(i.need_min for i in out.shown if not i.pinned) <= out.remaining_min
    ranked_ids = [i.task_id for i in out.ranked]
    scored_shown = [i.task_id for i in out.shown if not i.pinned]
    assert scored_shown == [t for t in ranked_ids if t in scored_shown]


@PROP
@given(tasks=task_lists(), data=st.data())
def test_property_input_order_does_not_matter_and_reorder_stays_inside_the_pool(
    tasks: list[FocusTask], data: st.DataObject
) -> None:
    shuffled = data.draw(st.permutations(tasks))
    a, b = rank(tasks), rank(list(shuffled))
    assert [i.task_id for i in a.shown] == [i.task_id for i in b.shown]
    ids = data.draw(st.lists(st.integers(-1, 14), max_size=8))
    shown = fc.reorder(a, ids)
    pool = {i.task_id for i in a.pool}
    position = {i.task_id: n for n, i in enumerate(shown)}
    assert [i.pinned for i in shown] == sorted((i.pinned for i in shown), reverse=True)
    beyond_pool = {i.task_id for i in a.ranked} - pool
    for outside in beyond_pool & set(position):
        for inside in pool & set(position):
            assert position[inside] < position[outside], "the model pulled an item from outside the top 5 forward"
    assert len(shown) <= 3
