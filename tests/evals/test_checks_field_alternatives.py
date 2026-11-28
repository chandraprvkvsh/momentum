"""A live check may name alternative payload paths ("due_date|fire_local"): the model may pick task or reminder."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from evals import checks


def prop(**payload: Any) -> Any:
    return SimpleNamespace(payload=payload)


def test_any_alternative_path_may_match() -> None:
    fields = {"due_date|fire_local": {"contains": "2026-11-25"}}
    assert checks._fields_ok(prop(due_date="2026-11-25"), fields)
    assert checks._fields_ok(prop(fire_local="2026-11-25T17:00"), fields)
    assert not checks._fields_ok(prop(fire_local="2026-11-26T17:00"), fields)
    assert not checks._fields_ok(prop(title="x"), fields)


def test_plain_paths_still_all_have_to_match() -> None:
    assert checks._fields_ok(prop(a=1, b=2), {"a": 1, "b": 2})
    assert not checks._fields_ok(prop(a=1, b=3), {"a": 1, "b": 2})
