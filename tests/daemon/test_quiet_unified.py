"""D12: there is ONE quiet-hours setting. What the owner saves in the app is what the reminder daemon
obeys (it used to read config.toml / the built-in 21:30-08:00 instead, so a soft nudge due at 07:00 was held to 08:00
although the owner had saved 22:00-07:00)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from dhelpers import make_env, one_off

from momentum.config import Settings
from momentum.db import repo
from momentum.services import context

NOW = datetime(2027, 1, 13, 0, 0, tzinfo=UTC)


def test_a_soft_nudge_due_at_07_is_sent_at_07_when_the_owner_saved_22_to_07(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=datetime(2027, 1, 13, 6, 59, tzinfo=UTC))
    context.set_quiet_hours(env.db, "22:00", "07:00", now=env.clock.now_utc())
    soft = one_off(env, datetime(2027, 1, 13, 7, 0, tzinfo=UTC), "Tidy desk", cls="soft")
    env.tick()
    assert env.lines() == [] and env.instance(soft)["status"] == "pending", "06:59 is still quiet"
    env.clock.set(datetime(2027, 1, 13, 7, 0, tzinfo=UTC))
    env.tick()
    assert [x["title"] for x in env.lines()] == ["Tidy desk"], "quiet hours ended at 07:00, so it goes out at 07:00"


def test_without_a_saved_choice_the_config_value_still_applies(tmp_path: Path) -> None:
    env = make_env(tmp_path, start=datetime(2027, 1, 13, 7, 30, tzinfo=UTC), quiet_start="22:00", quiet_end="08:00")
    one_off(env, datetime(2027, 1, 13, 7, 30, tzinfo=UTC), "Tidy desk", cls="soft")
    env.tick()
    assert env.lines() == [], "the built-in/config window is used until the owner saves one"


def test_the_effective_settings_overlay_is_one_function_for_web_and_daemon(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    base = Settings(quiet_start="20:00", quiet_end="06:00")
    assert context.effective_settings(env.db, base).quiet_start == "20:00"
    context.set_quiet_hours(env.db, "23:00", "05:00", now=NOW)
    got = context.effective_settings(env.db, base)
    assert (got.quiet_start, got.quiet_end) == ("23:00", "05:00")
    assert (context.get_settings(env.db).quiet_start, context.get_settings(env.db).quiet_end) == ("23:00", "05:00")


def duration(start: str, end: str) -> int:
    s, e = (int(start[:2]) * 60 + int(start[3:]), int(end[:2]) * 60 + int(end[3:]))
    return (e - s) % 1440


def test_migration_keeps_the_stricter_of_the_app_value_and_the_config_value(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    context.set_quiet_hours(env.db, "23:00", "06:00", now=NOW)  # 7 h saved in the app
    config = Settings(quiet_start="21:00", quiet_end="08:00")  # 11 h in config.toml: stricter
    assert context.unify_quiet_hours(env.db, config, now=NOW) == ("21:00", "08:00")
    assert (repo.get_setting(env.db, "quiet_start"), repo.get_setting(env.db, "quiet_end")) == ("21:00", "08:00")
    context.set_quiet_hours(env.db, "22:00", "07:00", now=NOW)  # a later deliberate choice is never overridden again
    assert context.unify_quiet_hours(env.db, config, now=NOW) is None
    assert (repo.get_setting(env.db, "quiet_start"), repo.get_setting(env.db, "quiet_end")) == ("22:00", "07:00")


def test_migration_keeps_the_app_value_when_it_is_the_stricter_one(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    context.set_quiet_hours(env.db, "20:00", "09:00", now=NOW)
    assert context.unify_quiet_hours(env.db, Settings(quiet_start="23:00", quiet_end="06:00"), now=NOW) is None
    assert (repo.get_setting(env.db, "quiet_start"), repo.get_setting(env.db, "quiet_end")) == ("20:00", "09:00")


def test_migration_adopts_an_explicit_config_value_when_nothing_was_saved_and_ignores_the_default(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)
    assert context.unify_quiet_hours(env.db, Settings(), now=NOW) is None
    assert repo.get_setting(env.db, "quiet_start") is None, "the built-in default is not copied into the database"
    env2 = make_env(tmp_path / "second")
    assert context.unify_quiet_hours(env2.db, Settings(quiet_start="22:30", quiet_end="07:30"), now=NOW) == (
        "22:30",
        "07:30",
    )
    assert context.get_settings(env2.db).quiet_start == "22:30"


def test_a_saved_value_equal_to_nothing_stricter_than_default_wins_over_the_default(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    context.set_quiet_hours(env.db, "22:00", "07:00", now=NOW)  # shorter than the default 21:30-08:00, on purpose
    assert context.unify_quiet_hours(env.db, Settings(), now=NOW) is None
    assert context.get_settings(env.db).quiet_end == "07:00"


def test_starting_the_app_runs_the_migration_from_config_toml(tmp_path: Path) -> None:
    from momentum import paths
    from momentum.db import connection, migrate
    from momentum.web.app import create_app

    db_file = tmp_path / "data" / "app.db"
    conn = connection.connect(db_file)
    migrate.migrate(conn, backups_dir=tmp_path / "b", now=NOW)
    context.set_quiet_hours(conn, "23:00", "06:00", now=NOW)
    conn.close()
    cfg = paths.config_file()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text('[nudges]\nquiet_start = "21:00"\nquiet_end = "08:00"\n')
    create_app(db_path=db_file, backups_dir=tmp_path / "b")
    conn = connection.connect(db_file)
    assert (repo.get_setting(conn, "quiet_start"), repo.get_setting(conn, "quiet_end")) == ("21:00", "08:00")
    conn.close()
