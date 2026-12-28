"""Eval engine, live mode: an accept that hits a blocking question picks the first chip, like a person tapping it."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from svc_helpers import Env, item, parse_reply

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals import engine  # noqa: E402
from momentum.services import proposals  # noqa: E402

THURSDAY = {"type": "weekday", "weekday": "thursday", "which": "this"}  # a day with no time: asks "What time?"


def _ctx(env: Env, mode: str) -> Any:
    return SimpleNamespace(db=env.db, mode=mode, now=env.now, tz=env.tz, refs={}, recorded={})


def _open_reminder(env: Env) -> proposals.Proposal:
    env.reply(
        parse_reply([item("reminder", "Ring the bank", "ring the bank Thursday", when_text="Thursday", when=THURSDAY)])
    )
    out = env.capture("ring the bank Thursday")
    prop = proposals.get_proposal(env.db, out.proposal_ids[0])
    assert prop is not None
    with pytest.raises(proposals.NeedsAnswer):
        proposals.accept(env.db, prop.id, now=env.now)
    return prop


def test_live_accept_picks_the_first_chip_on_a_blocking_question(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    prop = _open_reminder(env)
    monkeypatch.setattr(engine, "find_proposals", lambda _ctx, _where: [prop])
    lines = engine.h_accept(_ctx(env, "live"), {"proposal": {}})
    assert lines[0].startswith("(live) the person picked the first chip")
    assert "accepted proposal" in lines[-1]
    assert env.count("reminders") == 1


def test_fake_mode_never_auto_answers(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    prop = _open_reminder(env)
    monkeypatch.setattr(engine, "find_proposals", lambda _ctx, _where: [prop])
    with pytest.raises(proposals.NeedsAnswer):
        engine.h_accept(_ctx(env, "fake"), {"proposal": {}})
    assert env.count("reminders") == 0
