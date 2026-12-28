"""Gathering facts: local blocks and tasks, quick log, consent gating, fake sources, and the confirm step."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from momentum._core.timeutil.zones import utc_to_local

from momentum.balance import service, store
from momentum.balance.adapters.vitalis import VitalisFacts
from momentum.balance.adapters.work import WorkFacts
from momentum.balance.service import Readers
from momentum.config import Settings
from momentum.db import repo
from momentum.db.connection import write_tx
from momentum.services import proposals

T0 = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)  # a Friday
TZ = "Europe/London"
SETTINGS = Settings()
TODAY = date(2026, 11, 27)


def gather(db: sqlite3.Connection, readers: Readers | None = None, now: datetime = T0) -> service.BalanceView:
    return service.gather(db, now=now, tz=TZ, settings=SETTINGS, readers=readers)


def row(view: service.BalanceView, metric: str) -> Any:
    return next(r for r in view.rows if r.metric == metric)


def add_block(
    db: sqlite3.Connection,
    title: str,
    start: datetime,
    minutes: int = 60,
    *,
    status: str = "committed",
    kind: str = "task",
) -> None:
    end = start + timedelta(minutes=minutes)
    with write_tx(db):
        repo.insert_time_block(
            db, int(start.timestamp()), task_id=None, title=title,
            start_local=utc_to_local(start, TZ).strftime("%Y-%m-%dT%H:%M"),
            end_local=utc_to_local(end, TZ).strftime("%Y-%m-%dT%H:%M"), tz=TZ,
            start_utc=int(start.timestamp()), end_utc=int(end.timestamp()), kind=kind, pinned=0, status=status,
        )  # fmt: skip


class Spy:
    def __init__(
        self, work: WorkFacts | Exception | None = None, vitalis: VitalisFacts | Exception | None = None
    ) -> None:
        self.calls: list[str] = []
        self._work, self._vitalis = work, vitalis

    def readers(self) -> Readers:
        def work(url: str, token: str, week_start: date, today: date) -> WorkFacts:
            self.calls.append("work")
            if isinstance(self._work, Exception):
                raise self._work
            return self._work or WorkFacts(False, "no fake")

        def vitalis(path: str, week: Any, minutes: int) -> VitalisFacts:
            self.calls.append("vitalis")
            if isinstance(self._vitalis, Exception):
                raise self._vitalis
            return self._vitalis or VitalisFacts(exercise_reason="no fake", sleep_reason="no fake")

        return Readers(work=work, vitalis=vitalis)


def test_empty_database_gives_zero_counts_and_unavailable_outreach(db: sqlite3.Connection) -> None:
    view = gather(db)
    assert row(view, "exercise").done == 0 and row(view, "quality_time").done == 0
    assert row(view, "outreach").done is None and "turned off" in row(view, "outreach").sentence
    assert view.warning is None and view.suggestions, "an empty week still offers protected blocks"


def test_sources_are_not_called_without_consent(db: sqlite3.Connection) -> None:
    spy = Spy(WorkFacts(True, outreach_sent=9), VitalisFacts(exercise_days=("2026-11-24",)))
    view = gather(db, spy.readers())
    assert spy.calls == [] and row(view, "outreach").done is None
    assert [s.status for s in view.sources if s.name != "Planner and quick log"] == ["off", "off"]


def test_consented_sources_feed_the_counts_and_dedupe_by_day(db: sqlite3.Connection) -> None:
    store.set_consent(db, "work", True, now_s=1)
    store.set_consent(db, "vitalis", True, now_s=1)
    store.add_log(db, kind="exercise", local_date="2026-11-24", minutes=30, label=None, today=TODAY, now_s=1)
    spy = Spy(
        WorkFacts(True, outreach_sent=9, deadline_days=(6,), as_of="2026-11-27T09:00:00Z"),
        VitalisFacts(("2026-11-24", "2026-11-25"), None, ("2026-11-23",), ("2026-11-23", "2026-11-24"), None),
    )
    view = gather(db, spy.readers())
    assert sorted(spy.calls) == ["vitalis", "work"]
    assert row(view, "outreach").done == 9
    assert row(view, "exercise").done == 2  # 24th from both sources counts once, plus the 25th
    assert row(view, "sleep").done == 1 and row(view, "sleep").logged == 2
    assert view.deadline_days == (6,)


def test_a_failing_or_raising_source_is_a_reason_never_an_exception(db: sqlite3.Connection) -> None:
    store.set_consent(db, "work", True, now_s=1)
    store.set_consent(db, "vitalis", True, now_s=1)
    view = gather(db, Spy(RuntimeError("boom"), ValueError("bad")).readers())
    assert "unavailable" in row(view, "outreach").sentence and "RuntimeError" in row(view, "outreach").sentence
    assert row(view, "exercise").done == 0 and row(view, "exercise").note and "ValueError" in row(view, "exercise").note
    assert any(s.status.startswith("unavailable") for s in view.sources)


def test_partial_work_reply_without_outreach_stays_unavailable(db: sqlite3.Connection) -> None:
    store.set_consent(db, "work", True, now_s=1)
    view = gather(
        db,
        Spy(WorkFacts(True, outreach_sent=None, outreach_reason="the summary has no valid outreach count")).readers(),
    )
    assert row(view, "outreach").done is None and "no valid outreach count" in row(view, "outreach").sentence


def test_quick_log_feeds_counts_and_sleep_uses_the_owners_target(db: sqlite3.Connection) -> None:
    for kind, day, minutes in (
        ("relationship", "2026-11-25", 90),
        ("sleep", "2026-11-24", 480),
        ("sleep", "2026-11-25", 300),
        ("deep_work", "2026-11-24", 90),
        ("deep_work", "2026-11-24", 60),
    ):
        store.add_log(db, kind=kind, local_date=day, minutes=minutes, label=None, today=TODAY, now_s=1)
    view = gather(db)
    assert row(view, "quality_time").done == 1
    assert (row(view, "sleep").done, row(view, "sleep").logged) == (1, 2)
    assert row(view, "deep_work").done == 2
    store.set_sleep_min_hours(db, 5.0, now_s=2)
    assert row(gather(db), "sleep").done == 2


def test_entries_outside_the_week_do_not_count(db: sqlite3.Connection) -> None:
    store.add_log(db, kind="exercise", local_date="2026-11-20", minutes=30, label=None, today=TODAY, now_s=1)
    assert row(gather(db), "exercise").done == 0


def test_blocks_count_by_keyword_done_vs_planned(db: sqlite3.Connection) -> None:
    add_block(db, "Deep work: pitch", datetime(2026, 11, 24, 9, 0, tzinfo=UTC), status="done")
    add_block(db, "Gym", datetime(2026, 11, 25, 17, 0, tzinfo=UTC), status="done")
    add_block(db, "Gym", datetime(2026, 11, 28, 17, 0, tzinfo=UTC))  # planned, in the future
    add_block(
        db, "Gym", datetime(2026, 11, 26, 17, 0, tzinfo=UTC)
    )  # committed but in the past: neither done nor planned
    add_block(db, "Date night", datetime(2026, 11, 28, 19, 0, tzinfo=UTC))
    add_block(db, "Dentist", datetime(2026, 11, 28, 9, 0, tzinfo=UTC))
    add_block(db, "Gym buffer", datetime(2026, 11, 28, 6, 0, tzinfo=UTC), kind="buffer")
    view = gather(db)
    assert row(view, "deep_work").done == 1
    assert (row(view, "exercise").done, row(view, "exercise").planned) == (1, 1)
    assert (row(view, "quality_time").done, row(view, "quality_time").planned) == (0, 1)


def test_custom_keywords_change_the_matching(db: sqlite3.Connection) -> None:
    add_block(db, "Climbing wall", datetime(2026, 11, 25, 17, 0, tzinfo=UTC), status="done")
    assert row(gather(db), "exercise").done == 0
    targets = store.load_targets(db)
    targets["exercise"] = type(targets["exercise"])(**{**targets["exercise"].__dict__, "keywords": ("climbing",)})
    store.save_targets(db, targets, now_s=1)
    assert row(gather(db), "exercise").done == 1


def test_local_priority_tasks_make_a_deadline_signal(db: sqlite3.Connection) -> None:
    with write_tx(db):
        repo.insert_task(db, 1, title="Investor update", next_action="draft", due_date="2026-12-01", priority=1)
        repo.insert_task(db, 1, title="Low", next_action="x", due_date="2026-11-28", priority=3)
        repo.insert_task(db, 1, title="Far", next_action="x", due_date="2026-12-20", priority=1)
        repo.insert_task(db, 1, title="Old", next_action="x", due_date="2026-11-01", priority=1)
    assert gather(db).deadline_days == (4,)


def test_early_warning_appears_from_real_inputs_and_suggestions_avoid_busy_time(db: sqlite3.Connection) -> None:
    with write_tx(db):
        repo.insert_task(db, 1, title="Demo day", next_action="rehearse", due_date="2026-12-02", priority=1)
    view = gather(db)
    assert view.warning is not None and view.warning.signals == ("exercise", "relationship", "deadline")
    add_block(db, "Board call", datetime(2026, 11, 27, 18, 0, tzinfo=UTC), 180)
    for s in gather(db).suggestions:
        assert not (
            s.start_utc < int(datetime(2026, 11, 27, 21, 0, tzinfo=UTC).timestamp())
            and s.end_utc > int(datetime(2026, 11, 27, 18, 0, tzinfo=UTC).timestamp())
        )


def test_confirm_creates_one_ordinary_proposal_and_no_block(db: sqlite3.Connection) -> None:
    view = gather(db)
    chosen = next(s for s in view.suggestions if s.metric == "quality_time")
    batch = service.confirm_suggestion(db, key=chosen.key, now=T0, tz=TZ, settings=SETTINGS)
    (prop,) = proposals.list_proposals(db, batch_id=batch)
    assert prop.status == "proposed" and prop.kind == "time_block" and prop.origin == "schedule"
    assert prop.payload["start_utc"] == chosen.start_utc and prop.payload["title"] == "Time together"
    assert db.execute("SELECT count(*) FROM time_blocks").fetchone()[0] == 0, "nothing is booked before accept"
    again = gather(db)
    assert chosen.key not in {s.key for s in again.suggestions}, "an open proposal is not suggested twice"
    proposals.accept(db, prop.id, now=T0)
    (block,) = repo.list_time_blocks(db)
    assert (block["title"], block["kind"], block["status"], block["origin_proposal_id"]) == (
        "Time together",
        "fixed",
        "committed",
        prop.id,
    )


@pytest.mark.parametrize(
    "key", ["", "nonsense", "quality_time:1:2", "exercise:9999999999:9999999999", "quality_time:abc:def"]
)
def test_a_forged_or_stale_key_creates_nothing(db: sqlite3.Connection, key: str) -> None:
    with pytest.raises(service.ConfirmRefused):
        service.confirm_suggestion(db, key=key, now=T0, tz=TZ, settings=SETTINGS)
    assert db.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_json_view_has_counts_and_no_log_labels_or_paths(db: sqlite3.Connection) -> None:
    store.add_log(
        db, kind="relationship", local_date="2026-11-25", minutes=60, label="Quiet dinner", today=TODAY, now_s=1
    )
    store.save_source_config(
        db, store.SourceConfig("http://127.0.0.1:1", "/home/z/secret-token", "/home/z/v.db"), now_s=1
    )
    text = repr(service.to_json(gather(db)))
    for private in ("Quiet dinner", "/home/z", "secret-token"):
        assert private not in text
