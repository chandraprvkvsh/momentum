"""JSON export/import round trip, Markdown export, file modes and import validation."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from svc_helpers import T0, Env, add_task, item, parse_reply

from momentum.config import Settings
from momentum.db import connection, migrate, repo
from momentum.services import context, export, plan, proposals


def populate(env: Env) -> None:
    context.save_section(env.db, "routines", "Gym on Tuesdays", now=env.now)
    context.set_availability(
        env.db, [{"weekday": d, "start": "08:00", "end": "20:00", "kind": "work"} for d in range(7)], now=env.now
    )
    env.reply(
        parse_reply(
            [
                item(
                    "reminder",
                    "Phone the plumber",
                    "phone the plumber at 3pm",
                    when_text="at 3pm",
                    when={"type": "relative_day", "days": 0, "time": "15:00"},
                ),
                item(
                    "task",
                    "Fetch the parcel",
                    "fetch the parcel tomorrow morning",
                    when_text="tomorrow morning",
                    when={"type": "relative_day", "days": 1, "part_of_day": "morning"},
                    estimate_minutes=30,
                ),
                item(
                    "task",
                    "Water the plants",
                    "water the plants every day at 7am",
                    recurrence={"freq": "daily", "time": "07:00"},
                    when_text="at 7am",
                ),
            ]
        )
    )
    out = env.capture(
        "phone the plumber at 3pm, fetch the parcel tomorrow morning and water the plants every day at 7am"
    )
    for pid in out.proposal_ids[:2]:
        env.accept(pid)
    proposals.reject(env.db, out.proposal_ids[2], now=env.now)
    add_task(env.db, "Manual task", estimate_min=45)
    res = plan.propose_schedule(env.db, now=env.now, tz=env.tz)
    proposals.accept_all(env.db, res.batch_id, now=env.now)
    env.capture("I want to kill myself")  # a held capture is part of the data too (placeholder text only)


def new_db(tmp_path: Path, name: str) -> Any:
    conn = connection.connect(tmp_path / name)
    migrate.migrate(conn, backups_dir=tmp_path / (name + "-bk"), now=T0)
    return conn


def test_round_trip_is_exact(env: Env, tmp_path: Path) -> None:
    populate(env)
    data = export.export_data(env.db, now=env.now)
    assert data["format"] == "momentum-export" and data["schema_version"] == migrate.current_version(env.db)
    assert data["tables"]["captures"][0]["raw_text"].startswith("phone the plumber"), "original text is kept"
    target = new_db(tmp_path, "restore.db")
    export.import_data(target, json.loads(json.dumps(data)), now=env.now)
    again = export.export_data(target, now=env.now)
    assert again["tables"] == data["tables"]
    assert repo.list_rows(target, "tasks") and proposals.unconfirmed_llm_rows(target) == 0
    target.close()


def test_import_refuses_a_non_empty_database_unless_replacing(env: Env, tmp_path: Path) -> None:
    populate(env)
    data = export.export_data(env.db, now=env.now)
    target = new_db(tmp_path, "restore.db")
    add_task(target, "Existing")
    with pytest.raises(export.ImportRefused, match="not empty"):
        export.import_data(target, data, now=env.now)
    assert len(repo.list_rows(target, "tasks")) == 1
    export.import_data(target, data, now=env.now, replace=True)
    assert export.export_data(target, now=env.now)["tables"] == data["tables"]
    target.close()


def first_start(db: Any, start: str = "22:00", end: str = "07:00") -> None:
    context.unify_quiet_hours(db, replace(Settings(), quiet_start=start, quiet_end=end), now=T0)


def test_import_into_a_database_the_app_has_started_once(env: Env, tmp_path: Path) -> None:
    populate(env)
    first_start(env.db, "21:00", "08:00")
    repo.set_setting(env.db, "daemon_heartbeat_utc", 1, 1)
    data = export.export_data(env.db, now=env.now)
    target = new_db(tmp_path, "restore.db")
    first_start(target, "21:00", "08:00")  # the same config.toml: marker and the same quiet hours
    repo.set_setting(target, "daemon_heartbeat_utc", 2, 2)
    written = export.import_data(target, data, now=env.now)
    assert repo.get_setting(target, "daemon_heartbeat_utc") == 2, "the newer heartbeat stays"
    after = export.export_data(target, now=env.now)["tables"]
    assert written == sum(len(rows) for rows in data["tables"].values()) - 1
    for tables in (after, data["tables"]):
        tables["settings"] = [r for r in tables["settings"] if r["key"] != "daemon_heartbeat_utc"]
    assert after == data["tables"], "everything else is restored exactly"
    target.close()


def test_import_never_takes_daemon_state_back_in_time(env: Env, tmp_path: Path) -> None:
    populate(env)
    repo.set_setting(env.db, "daemon_notice:x", "claimed", 1)
    repo.set_setting(env.db, "daemon_notice:y", "sent", 1)
    data = export.export_data(env.db, now=env.now)
    target = new_db(tmp_path, "restore.db")
    context.unify_quiet_hours(target, Settings(), now=T0)  # no config.toml quiet hours: only the marker
    repo.set_setting(target, "daemon_notice:x", "sent", 2)
    export.import_data(target, data, now=env.now)
    assert repo.get_setting(target, "daemon_notice:x") == "sent", "a notice already sent is not sent again"
    assert repo.get_setting(target, "daemon_notice:y") == "sent", "a row only the file has is still restored"
    target.close()


def test_import_after_a_default_first_start_keeps_daemon_rows_the_file_lacks(env: Env, tmp_path: Path) -> None:
    populate(env)
    data = export.export_data(env.db, now=env.now)
    target = new_db(tmp_path, "restore.db")
    context.unify_quiet_hours(target, Settings(), now=T0)
    repo.set_setting(target, "daemon_heartbeat_utc", 2, 2)
    export.import_data(target, data, now=env.now)
    assert repo.get_setting(target, "daemon_heartbeat_utc") == 2
    assert repo.get_setting(target, context.QUIET_UNIFIED_KEY) is None, "unification runs again on the old values"
    assert len(repo.list_rows(target, "captures")) == len(data["tables"]["captures"])
    target.close()


@pytest.mark.parametrize("in_file", [None, ("23:00", "06:00")])
def test_import_never_silently_replaces_different_quiet_hours(
    env: Env, tmp_path: Path, in_file: tuple[str, str] | None
) -> None:
    if in_file:
        context.set_quiet_hours(env.db, *in_file, now=env.now)
    data = export.export_data(env.db, now=env.now)
    target = new_db(tmp_path, "restore.db")
    first_start(target, "21:00", "08:00")
    before = export.export_data(target, now=env.now)["tables"]
    with pytest.raises(export.ImportRefused, match="not empty"):
        export.import_data(target, data, now=env.now)
    assert export.export_data(target, now=env.now)["tables"] == before
    target.close()


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(format="something-else"), "format"),
        (lambda d: d.update(schema_version=d["schema_version"] + 1), "newer"),
        (lambda d: d["tables"].update(evil=[{"id": 1}]), "unknown table"),
        (lambda d: d["tables"]["tasks"][0].update(nonsense=1), "unknown column"),
        (lambda d: d.update(tables=[]), "tables"),
        (lambda d: d["tables"].update(tasks="nope"), "rows"),
    ],
)
def test_import_validates_the_file_and_changes_nothing_on_refusal(
    env: Env, tmp_path: Path, mutate: Any, message: str
) -> None:
    populate(env)
    data = json.loads(json.dumps(export.export_data(env.db, now=env.now)))
    mutate(data)
    target = new_db(tmp_path, "restore.db")
    with pytest.raises(export.ImportRefused, match=message):
        export.import_data(target, data, now=env.now)
    assert all(repo.list_rows(target, t) == [] for t in ("tasks", "captures", "proposals"))
    target.close()


def test_a_constraint_failure_mid_import_rolls_everything_back(env: Env, tmp_path: Path) -> None:
    populate(env)
    data = json.loads(json.dumps(export.export_data(env.db, now=env.now)))
    data["tables"]["tasks"][-1]["priority"] = 9  # violates CHECK(priority BETWEEN 1 AND 3)
    target = new_db(tmp_path, "restore.db")
    with pytest.raises(export.ImportRefused, match="constraint"):
        export.import_data(target, data, now=env.now)
    assert repo.list_rows(target, "captures") == [] and repo.list_rows(target, "tasks") == []
    target.close()


def test_import_gate_still_applies_to_forged_files(env: Env, tmp_path: Path) -> None:
    """An export that claims a task came from an unaccepted proposal is refused by the DB trigger."""
    populate(env)
    data = json.loads(json.dumps(export.export_data(env.db, now=env.now)))
    victim = next(p for p in data["tables"]["proposals"] if p["status"] == "rejected")
    task = next(t for t in data["tables"]["tasks"] if t["origin_proposal_id"] is not None)
    task["origin_proposal_id"] = victim["id"]
    target = new_db(tmp_path, "restore.db")
    with pytest.raises(export.ImportRefused, match="unconfirmed proposal"):
        export.import_data(target, data, now=env.now)
    assert repo.list_rows(target, "tasks") == []
    target.close()


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_files_are_written_0600_with_a_header(env: Env, tmp_path: Path) -> None:
    populate(env)
    out = tmp_path / "exports"
    j = export.write_json_export(env.db, out / "backup.json", now=env.now)
    m = export.write_markdown_export(env.db, out / "backup.md", now=env.now)
    assert mode(j) == 0o600 and mode(m) == 0o600 and mode(out) == 0o700
    loaded = export.read_export(j)
    assert loaded["format"] == "momentum-export" and "personal data" in loaded["_header"].lower()
    text = m.read_text(encoding="utf-8")
    assert text.startswith("<!--") and "personal data" in text.lower()
    assert "Fetch the parcel" in text and "phone the plumber at 3pm" in text and "Gym on Tuesdays" in text
    j.chmod(0o644)
    export.write_json_export(env.db, j, now=env.now)
    assert mode(j) == 0o600, "an existing file is tightened too"


def test_export_refuses_to_write_through_a_symlink(env: Env, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(export.ExportError, match="symlink"):
        export.write_json_export(env.db, link, now=env.now)
    assert target.read_text(encoding="utf-8") == "keep"


def test_read_export_rejects_bad_files(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(export.ImportRefused, match="JSON"):
        export.read_export(bad)
    big = tmp_path / "big.json"
    big.write_text("[" + "0," * 10 + "0]", encoding="utf-8")
    with pytest.raises(export.ImportRefused, match="object"):
        export.read_export(big)
