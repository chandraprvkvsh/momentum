"""The voice upload runs the same crisis screen (code detector, then the model backstop) before voice_cleanup."""

from __future__ import annotations

import json
from typing import Any

from test_voice_web import install, upload
from voicehelpers import webm_stub
from webhelpers import Site

TEXT = "I keep thinking nobody would care how this week goes"


def requests_by_kind(site: Site) -> tuple[list[Any], list[Any]]:
    return site.backstop_requests(), site.chat_requests()


def test_backstop_crisis_holds_the_transcript_and_skips_cleanup(site: Site) -> None:
    site.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    install(site, text=TEXT)
    resp = upload(site, webm_stub(), "audio/webm", extra={"X-Voice-Cleanup": "1"})
    body = resp.json()
    assert body["status"] == "held" and TEXT not in resp.text and "raw" not in body
    backstop, other = requests_by_kind(site)
    assert len(backstop) == 1 and other == []


def test_backstop_false_lets_the_transcript_through(site: Site) -> None:
    site.ctl.script_backstop([{"content": json.dumps({"crisis": False})}])
    install(site, text="Ring the vet tomorrow at four.")
    body = upload(site, webm_stub(), "audio/webm").json()
    assert body["status"] == "ok" and body["raw"] == "Ring the vet tomorrow at four."
    assert len(requests_by_kind(site)[0]) == 1


def test_unavailable_backstop_does_not_block_voice(site: Site) -> None:
    site.ctl.script_backstop([{"status": 400}])
    install(site, text="Ring the vet tomorrow at four.")
    body = upload(site, webm_stub(), "audio/webm").json()
    assert body["status"] == "ok"


def test_code_hit_makes_no_model_call(site: Site) -> None:
    install(site, text="I want to kill myself")
    assert upload(site, webm_stub(), "audio/webm").json()["status"] == "held"
    assert requests_by_kind(site) == ([], [])
