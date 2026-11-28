"""The /capture route screens typed text with the crisis backstop before parse_capture (ADDENDUM-4)."""

from __future__ import annotations

import json

from webhelpers import Site, item, parse_reply

from momentum import safety

TEXT = "UNIQUEBACKSTOP7 I keep thinking nobody would care how this week goes"


def test_backstop_crisis_on_a_typed_capture_shows_only_the_fixed_copy(site: Site) -> None:
    site.ctl.script_backstop([{"content": json.dumps({"crisis": True})}])
    resp = site.web.post("/capture", {"text": TEXT, "source": "text"})
    body = resp.text.replace("&#39;", "'").replace("&amp;", "&")
    assert resp.status_code == 200 and safety.crisis_copy("US").text in body
    assert "UNIQUEBACKSTOP7" not in body and "<textarea" not in body
    assert site.count("proposals") == 0 and site.chat_requests() == [] and len(site.backstop_requests()) == 1
    assert "UNIQUEBACKSTOP7" not in str([tuple(r) for r in site.db.execute("SELECT * FROM captures")])


def test_backstop_false_lets_the_capture_reach_parse(site: Site) -> None:
    site.ctl.script_backstop([{"content": json.dumps({"crisis": False})}])
    site.reply(parse_reply([item("task", "Ring the vet", "ring the vet")]))
    site.web.post_follow("/capture", {"text": "ring the vet", "source": "text"})
    assert site.count("proposals") == 1 and len(site.chat_requests()) == 1
