"""Hostile or mistyped input gets a plain answer, never a 500."""

from __future__ import annotations

import json

import pytest

from momentum import cli

HUGE = "99999999999999999999999"


def _upload(site, payload: bytes, **data):
    return site.web.post("/settings/import", data, files={"file": ("x.json", payload, "application/json")})


@pytest.mark.parametrize(
    "path,data",
    [
        (f"/tasks/{HUGE}/done", {}),
        (f"/proposals/{HUGE}/reject", {}),
        (f"/balance/log/{HUGE}/delete", {}),
        (f"/reminders/{HUGE}/stop", {}),
        ("/balance/log", {"kind": "sleep", "hours": "inf", "date": "2026-11-27"}),
        ("/balance/log", {"kind": "sleep", "hours": "1e400", "date": "2026-11-27"}),
        ("/context/availability/add", {"start": "09:00", "end": "10:00", "kind": "work"}),
        ("/context/availability/add", {"weekday": HUGE, "start": "09:00", "end": "10:00", "kind": "work"}),
        ("/capture/manual", {"title": "x", "estimate_min": HUGE}),
        ("/settings/notifications/snooze", {"minutes": HUGE}),
        ("/habits/999/offer", {}),
        ("/instances/999/snooze", {"option": "10m"}),
    ],
)
def test_no_500(site, path, data):
    assert site.web.post(path, data).status_code < 500


def test_huge_capture_id_in_query(site):
    assert site.web.get(f"/capture/manual?capture={HUGE}").status_code < 500


@pytest.mark.parametrize(
    "payload",
    [
        b"[" * 100_000,
        json.dumps({"format": "?"}).encode(),
    ],
)
def test_bad_import_file(site, payload):
    assert _upload(site, payload).status_code == 303


@pytest.mark.parametrize(
    "row",
    [
        {"key": "load_cap_min", "value_json": "not json", "updated_utc": 1},
        {"key": "load_cap_min", "value_json": "1", "updated_utc": 2**80},
    ],
)
def test_import_of_bad_values_is_refused(site, row):
    from momentum.services import export

    data = export.export_data(site.db, now=site.clock.now_utc())
    data["tables"]["settings"] = [row]
    r = _upload(site, json.dumps(data).encode(), replace_confirm="replace everything")
    assert r.status_code == 303
    assert site.web.get("/settings").status_code == 200
    assert site.web.get("/").status_code == 200


@pytest.mark.parametrize("argv", [["serve", "--port", "70000"], ["doctor", "--gap", "-1"], ["doctor", "--gap", "nan"]])
def test_cli_bad_numbers(argv, capsys):
    try:
        code = cli.main(argv)
    except SystemExit as exc:
        code = exc.code
    assert code == 2
