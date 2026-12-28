"""Balance storage: migration, targets, quick log (privacy), consent defaults, source locations, export and erase."""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest

from momentum.balance import store
from momentum.balance.model import DEFAULT_TARGETS, Target
from momentum.db import migrate
from momentum.services import export

TODAY = date(2026, 11, 27)
NOW_S = 1_795_000_000


def test_migration_adds_only_new_tables_and_leaves_notifications_alone(db: sqlite3.Connection) -> None:
    assert migrate.current_version(db) == migrate.latest_version() >= 3
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"balance_target", "balance_log", "balance_consent"} <= names
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='notifications'").fetchone()[0]
    assert "review_prompt" in sql and "balance" not in sql, "the nudge is stored under the existing kind"


def test_defaults_when_nothing_is_saved(db: sqlite3.Connection) -> None:
    assert store.load_targets(db) == DEFAULT_TARGETS
    assert store.consent(db) == {"work": False, "vitalis": False}
    assert store.sleep_min_minutes(db) == 420
    assert store.load_source_config(db) == store.SourceConfig()


def test_targets_round_trip_and_validate_as_a_whole(db: sqlite3.Connection) -> None:
    new = dict(DEFAULT_TARGETS)
    new["exercise"] = Target("exercise", 4, "06:30", "07:30", 45, (0, 2, 4), ("Gym", " climbing ", "gym"))
    store.save_targets(db, new, now_s=NOW_S)
    got = store.load_targets(db)["exercise"]
    assert got == Target("exercise", 4, "06:30", "07:30", 45, (0, 2, 4), ("gym", "climbing"))
    bad = dict(new)
    bad["rest"] = Target("rest", 2, "10:00", "09:00", 60, (5,))
    with pytest.raises(store.StoreError):
        store.save_targets(db, bad, now_s=NOW_S + 1)
    assert store.load_targets(db)["exercise"].target == 4, "a refused save writes nothing"


@pytest.mark.parametrize(
    "change",
    [
        {"target": 100}, {"target": -1}, {"block_min": 10}, {"block_min": 300}, {"window_start": "25:00"},
        {"window_end": "nonsense"}, {"weekdays": (7,)}, {"keywords": ("x",)}, {"keywords": tuple("abcdefghij")},
        {"block_min": 120, "window_start": "10:00", "window_end": "11:00"}, {"metric": "bogus"},
    ],
)  # fmt: skip
def test_target_validation_refuses(change: dict[str, object]) -> None:
    base = DEFAULT_TARGETS["quality_time"]
    fields = {**base.__dict__, **change}
    if "keywords" in change and len(change["keywords"]) > 8:  # type: ignore[arg-type]
        fields["keywords"] = tuple(f"word {c}" for c in "abcdefghij")
    with pytest.raises(store.StoreError):
        store.check_target(Target(**fields))


def test_a_corrupt_saved_row_falls_back_to_the_default(db: sqlite3.Connection) -> None:
    db.execute(
        "INSERT INTO balance_target(metric,target,window_start,window_end,block_min,weekdays,keywords,updated_utc) "
        "VALUES('rest',2,'18:00','17:00',60,'5','',1)"
    )
    assert store.load_targets(db)["rest"] == DEFAULT_TARGETS["rest"]


def test_the_schema_itself_rejects_bad_rows(db: sqlite3.Connection) -> None:
    for sql in (
        "INSERT INTO balance_log(kind,local_date,created_utc) VALUES('therapy','2026-11-27',1)",
        "INSERT INTO balance_log(kind,local_date,created_utc) VALUES('exercise','27/11/2026',1)",
        "INSERT INTO balance_log(kind,local_date,minutes,created_utc) VALUES('exercise','2026-11-27',0,1)",
        "INSERT INTO balance_log(kind,local_date,label,created_utc) VALUES('relationship','2026-11-27','"
        + "x" * 41
        + "',1)",
        "INSERT INTO balance_consent(source,enabled,updated_utc) VALUES('other',1,1)",
        "INSERT INTO balance_consent(source,enabled,updated_utc) VALUES('work',2,1)",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)


def test_log_stores_only_date_duration_and_a_clean_label(db: sqlite3.Connection) -> None:
    eid = store.add_log(
        db,
        kind="relationship",
        local_date="2026-11-25",
        minutes=90,
        label="  Date <b>night</b>\n ",
        today=TODAY,
        now_s=NOW_S,
    )
    (entry,) = store.list_log(db, date(2026, 11, 23), date(2026, 11, 29))
    assert entry == store.LogEntry(eid, "relationship", "2026-11-25", 90, "Date b night /b")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(balance_log)")}
    assert columns == {"id", "kind", "local_date", "minutes", "label", "created_utc"}


def test_labels_are_kept_only_for_relationship_entries_and_capped(db: sqlite3.Connection) -> None:
    store.add_log(
        db, kind="exercise", local_date="2026-11-26", minutes=30, label="not stored", today=TODAY, now_s=NOW_S
    )
    store.add_log(
        db, kind="relationship", local_date="2026-11-26", minutes=30, label="y" * 200, today=TODAY, now_s=NOW_S
    )
    got = {e.kind: e.label for e in store.list_log(db, TODAY.replace(day=1), TODAY)}
    assert got["exercise"] is None and got["relationship"] == "y" * 40


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "mood", "local_date": "2026-11-26", "minutes": 5},
        {"kind": "exercise", "local_date": "2026-11-28", "minutes": 30},  # tomorrow
        {"kind": "exercise", "local_date": "2026-01-01", "minutes": 30},  # too old
        {"kind": "exercise", "local_date": "yesterday", "minutes": 30},
        {"kind": "exercise", "local_date": "2026-11-26", "minutes": 0},
        {"kind": "exercise", "local_date": "2026-11-26", "minutes": 5000},
        {"kind": "sleep", "local_date": "2026-11-26", "minutes": None},
    ],
)  # fmt: skip
def test_log_refuses_bad_input(db: sqlite3.Connection, kwargs: dict[str, object]) -> None:
    with pytest.raises(store.StoreError):
        store.add_log(db, label=None, today=TODAY, now_s=NOW_S, **kwargs)  # type: ignore[arg-type]
    assert db.execute("SELECT count(*) FROM balance_log").fetchone()[0] == 0


def test_a_sleep_entry_replaces_the_same_night_and_delete_works(db: sqlite3.Connection) -> None:
    store.add_log(db, kind="sleep", local_date="2026-11-26", minutes=300, label=None, today=TODAY, now_s=NOW_S)
    second = store.add_log(db, kind="sleep", local_date="2026-11-26", minutes=450, label=None, today=TODAY, now_s=NOW_S)
    (entry,) = store.list_log(db, TODAY.replace(day=1), TODAY)
    assert (entry.id, entry.minutes) == (second, 450)
    assert store.delete_log(db, second) is True and store.delete_log(db, second) is False


def test_consent_is_off_until_switched_on_and_per_source(db: sqlite3.Connection) -> None:
    store.set_consent(db, "work", True, now_s=NOW_S)
    assert store.consent(db) == {"work": True, "vitalis": False}
    store.set_consent(db, "work", False, now_s=NOW_S + 1)
    assert store.consent(db)["work"] is False
    with pytest.raises(store.StoreError):
        store.set_consent(db, "assistant", True, now_s=NOW_S)


def test_source_config_stores_locations_and_refuses_non_local_or_relative(db: sqlite3.Connection) -> None:
    cfg = store.SourceConfig("http://127.0.0.1:8767", "/home/x/token", "/home/x/vitalis.db")
    store.save_source_config(db, cfg, now_s=NOW_S)
    assert store.load_source_config(db) == cfg
    for bad in (
        store.SourceConfig("http://example.com:80"), store.SourceConfig("https://127.0.0.1"),
        store.SourceConfig("http://user:pw@127.0.0.1"), store.SourceConfig(work_token_file="relative/token"),
        store.SourceConfig(vitalis_path="../etc/passwd"),
    ):  # fmt: skip
        with pytest.raises(store.StoreError):
            store.save_source_config(db, bad, now_s=NOW_S)
    assert store.load_source_config(db) == cfg


def test_sleep_target_bounds(db: sqlite3.Connection) -> None:
    store.set_sleep_min_hours(db, 6.5, now_s=NOW_S)
    assert store.sleep_min_minutes(db) == 390
    for bad in (2.0, 15.0):
        with pytest.raises(store.StoreError):
            store.set_sleep_min_hours(db, bad, now_s=NOW_S)


def test_export_and_import_round_trip_the_balance_tables(db: sqlite3.Connection, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from momentum.db import connection

    store.add_log(db, kind="exercise", local_date="2026-11-26", minutes=30, label=None, today=TODAY, now_s=NOW_S)
    store.set_consent(db, "vitalis", True, now_s=NOW_S)
    store.save_targets(
        db, {**DEFAULT_TARGETS, "rest": Target("rest", 3, "14:00", "16:00", 60, (5, 6), ("rest",))}, now_s=NOW_S
    )
    data = export.export_data(db, now=datetime(2026, 11, 27, tzinfo=UTC))
    assert {"balance_target", "balance_log", "balance_consent"} <= set(data["tables"])
    fresh = connection.connect(tmp_path / "fresh.db")
    migrate.migrate(fresh, backups_dir=tmp_path / "bk", now=datetime(2026, 11, 27, tzinfo=UTC))
    export.import_data(fresh, data, now=datetime(2026, 11, 27, tzinfo=UTC))
    assert store.consent(fresh)["vitalis"] is True and store.load_targets(fresh)["rest"].target == 3
    assert len(store.list_log(fresh, date(2026, 11, 1), TODAY)) == 1


def test_upgrade_from_version_2_adds_the_tables_and_keeps_every_row(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from momentum.db import connection

    now = datetime(2026, 11, 27, tzinfo=UTC)
    mig = tmp_path / "migs-v2"
    mig.mkdir()
    for m in migrate.discover()[:2]:
        (mig / m.name).write_text(m.sql)
    conn = connection.connect(tmp_path / "old.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=now, migrations_dir=mig)
    conn.execute("INSERT INTO settings(key, value_json, updated_utc) VALUES ('keep_me', '1', 1)")
    before = [tuple(r) for r in conn.execute("SELECT * FROM settings ORDER BY key")]
    result = migrate.migrate(conn, backups_dir=tmp_path / "bk", now=now)
    assert result.applied == (3,) and result.backup is not None
    assert [tuple(r) for r in conn.execute("SELECT * FROM settings ORDER BY key")] == before
    assert conn.execute("SELECT count(*) FROM balance_log").fetchone()[0] == 0
