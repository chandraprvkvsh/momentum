"""Balance page structure (collapsible parts, progress bars, first-run) and the Today glance card.

The written count is the source of truth; the bar is decoration (aria-hidden). Everything works without JavaScript.
"""

from __future__ import annotations

import re
from dataclasses import replace

from webhelpers import T0, Site

from momentum.balance import store
from momentum.balance.model import DEFAULT_TARGETS
from momentum.services import appearance

BROWSER = {"Accept": "text/html"}


def _details(html: str, heading_id: str) -> str:
    """The opening <details ...> tag that contains the heading with this id."""
    for m in re.finditer(r"<details[^>]*>(?:(?!</details>).)*?id=\"" + heading_id + '"', html, re.S):
        return re.findall(r"<details[^>]*>", m.group(0))[-1]
    raise AssertionError(f"no <details> around {heading_id}")


def _save_targets(site: Site, **targets: int) -> None:
    saved = {k: replace(v, target=targets.get(k, v.target)) for k, v in DEFAULT_TARGETS.items()}
    store.save_targets(site.db, saved, now_s=int(T0.timestamp()))


def _log(site: Site, kind: str, minutes: int | None = 30, day: str = "2026-11-26") -> None:
    store.add_log(site.db, kind=kind, local_date=day, minutes=minutes, label=None, today=T0.date(), now_s=1)


def _glance(html: str) -> str:
    m = re.search(r'<section aria-labelledby="balance-h">.*?</section>', html, re.S)
    return m.group(0) if m else ""


# ---------------------------------------------------------------- Balance page structure


def test_targets_and_sources_are_closed_details_and_counts_come_first(site: Site) -> None:
    html = site.web.get("/balance", headers=BROWSER).text
    for heading in ("targets-h", "src-h"):
        tag = _details(html, heading)
        assert " open" not in tag, f"{heading} should start closed"
    assert html.index('id="facts-h"') < html.index('id="log-h"') < html.index('id="sugg-h"')
    assert html.index('id="sugg-h"') < html.index('id="targets-h"') < html.index('id="src-h"')
    # the quick log sits directly under the counts (nothing but the summary and sources list between)
    between = html[html.index('id="facts-h"') : html.index('id="log-h"')]
    assert "<details" not in between and "<form" not in between


def test_details_use_a_native_summary_with_the_heading_and_need_no_script(site: Site) -> None:
    html = site.web.get("/balance").text
    assert html.count("<details") == 2 and html.count("<summary>") == 2
    assert '<summary><h2 id="targets-h">Targets and preferred times</h2></summary>' in html
    assert 'id="targets"' in html and 'id="sources"' in html  # hash targets inside the folded part
    assert "<script" not in html.replace('<script src="/static/app.js" defer></script>', "")


def test_a_refused_targets_save_opens_only_the_targets_section(site: Site) -> None:
    page = site.web.post_follow("/balance/targets", {"target_deep_work": "x"}).text
    assert "not a whole number" in page
    assert " open" in _details(page, "targets-h")
    assert " open" not in _details(page, "src-h")


def test_a_refused_sources_save_opens_only_the_sources_section(site: Site) -> None:
    page = site.web.post_follow("/balance/sources", {"work_url": "http://example.com:1", "consent_work": "on"}).text
    assert 'class="flash error"' in page
    assert " open" in _details(page, "src-h")
    assert " open" not in _details(page, "targets-h")


def test_an_error_in_the_quick_log_does_not_open_the_folded_parts(site: Site) -> None:
    page = site.web.post_follow("/balance/log", {"kind": "sleep", "date": "2026-11-26", "hours": "lots"}).text
    assert 'class="flash error"' in page
    assert " open" not in _details(page, "targets-h") and " open" not in _details(page, "src-h")


def test_a_successful_save_leaves_the_sections_closed_and_says_so(site: Site) -> None:
    page = site.web.post_follow("/balance/sources", {"work_url": "", "work_token_file": "", "vitalis_path": ""}).text
    assert "Sources saved." in page and " open" not in _details(page, "src-h")


def test_the_flash_section_does_not_stick_to_a_reload(site: Site) -> None:
    resp = site.web.post("/balance/targets", {"target_deep_work": "x"})
    url = resp.headers["location"]
    assert "open" in _details(site.web.get(url).text, "targets-h")
    assert " open" not in _details(site.web.get("/balance").text, "targets-h")


# ---------------------------------------------------------------- progress bars


def test_each_available_count_has_an_aria_hidden_progress_bar_next_to_its_text(site: Site) -> None:
    _log(site, "exercise")
    html = site.web.get("/balance").text
    cells = re.findall(r'<td data-label="Count">(.*?)</td>', html, re.S)
    assert cells
    bars = 0
    for cell in cells:
        text = re.sub(r"<progress.*?</progress>", "", cell, flags=re.S).strip()
        if "<progress" in cell:
            bars += 1
            m = re.search(
                r'<progress class="bar" max="(\d+)" value="(\d+)" aria-hidden="true">(\d+) of (\d+)</progress>', cell
            )
            assert m, cell
            assert m.group(1) == m.group(4) and m.group(2) == m.group(3)  # same numbers as the text
            assert re.fullmatch(r"\d+ of \d+", text)  # the written count is always there
        else:
            assert text == "not available"  # an unavailable count draws no bar
    assert bars >= 4
    assert 'max="3" value="1" aria-hidden="true">1 of 3' in html


def test_a_bar_never_overflows_when_the_count_passes_the_target(site: Site) -> None:
    _save_targets(site, exercise=1)
    for day in ("2026-11-24", "2026-11-25", "2026-11-26"):
        _log(site, "exercise", day=day)
    html = site.web.get("/balance").text
    assert 'max="1" value="1" aria-hidden="true">3 of 1' in html


# ---------------------------------------------------------------- first-run


def test_first_run_shows_three_short_steps_only_while_nothing_exists(site: Site) -> None:
    html = site.web.get("/balance").text
    assert 'id="first-h"' in html
    steps = re.search(r'id="first-h">.*?<ol>(.*?)</ol>', html, re.S).group(1)  # type: ignore[union-attr]
    assert steps.count("<li>") == 3 and 'href="#targets"' in steps
    _log(site, "rest", 45)
    assert 'id="first-h"' not in site.web.get("/balance").text


def test_first_run_is_gone_once_targets_are_saved(site: Site) -> None:
    _save_targets(site)
    assert 'id="first-h"' not in site.web.get("/balance").text


# ---------------------------------------------------------------- Today glance card


def test_today_card_is_off_until_targets_are_saved(site: Site) -> None:
    assert 'id="balance-h"' not in site.web.get("/").text  # defaults alone do not turn it on
    _save_targets(site, deep_work=0, outreach=0, exercise=0, sleep=0, quality_time=0, rest=0)
    assert 'id="balance-h"' not in site.web.get("/").text  # all targets 0 = nothing tracked


def test_today_card_empty_state_explains_the_first_step(site: Site) -> None:
    _save_targets(site)
    card = _glance(site.web.get("/").text)
    assert "Nothing counted yet this week" in card and "log one thing" in card
    assert 'href="/balance"' in card and "<progress" not in card


def test_today_card_shows_only_counts_that_exist_in_the_balance_pages_words(site: Site) -> None:
    _save_targets(site)
    _log(site, "exercise")
    html = site.web.get("/").text
    card = _glance(html)
    assert "Exercise sessions: 1 of 3" in card and "Deep work blocks: 0 of 4" in card
    assert "Outreach sent" not in card  # needs consent: not counted here, never shown as a number
    assert "not available" not in card and "unavailable" not in card
    assert 'aria-hidden="true"' in card and card.count("<progress") == card.count("<li>")
    assert 'href="/balance"' in card
    balance = site.web.get("/balance").text
    for line in re.findall(r"([A-Z][A-Za-z ]+): (\d+ of \d+)", card):
        assert f">{line[0]}</th>" in balance and f"{line[1]}" in balance


def test_today_card_respects_a_target_of_zero_and_can_be_hidden(site: Site) -> None:
    _save_targets(site, deep_work=0)
    _log(site, "exercise")
    assert "Deep work blocks" not in _glance(site.web.get("/").text)
    site.web.post("/settings/appearance/cards", {"action": "hide", "card": "balance"})
    assert 'id="balance-h"' not in site.web.get("/").text
    assert "balance" in dict(appearance.CARDS)


def test_today_never_contacts_the_optional_sources(site: Site) -> None:
    from momentum.balance.service import Readers

    calls: list[str] = []

    def boom(*_a: object) -> object:
        calls.append("read")
        raise AssertionError("Today must not read outside sources")

    site.app.state.ctx.balance_readers = Readers(work=boom, vitalis=boom)  # type: ignore[arg-type]
    store.set_consent(site.db, "work", True, now_s=1)
    store.set_consent(site.db, "vitalis", True, now_s=1)
    _save_targets(site)
    assert site.web.get("/").status_code == 200 and calls == []


# ---------------------------------------------------------------- no external requests


def test_pages_make_no_external_requests(site: Site) -> None:
    _save_targets(site)
    _log(site, "exercise")
    for path in ("/balance", "/"):
        html = site.web.get(path).text
        refs = re.findall(r'\b(?:src|href|action|data|poster)="([^"]*)"', html)
        assert not [r for r in refs if re.match(r"(?:[a-z][a-z0-9+.-]*:)?//", r, re.I)], path
        assert "url(" not in html and "@import" not in html
    css = (site.web.get("/static/app.css").text + site.web.get("/static/suite-tokens.css").text).lower()
    assert "@import" not in css and "http://" not in css and "https://" not in css


def test_today_card_does_not_say_nothing_counted_when_short_nights_are_logged(site: Site) -> None:
    """D13: 4 logged short nights are counted facts (0 of 5 reached the target), not "nothing"."""
    _save_targets(site)
    for day in ("2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"):
        _log(site, "sleep", 300, day)  # 5 h each: under the target
    card = _glance(site.web.get("/").text)
    assert "Nothing counted yet" not in card
    assert "Sleep nights at your target: 0 of 5" in card and "4 nights logged" in card


def test_today_card_still_says_nothing_when_nothing_at_all_exists(site: Site) -> None:
    _save_targets(site)
    assert "Nothing counted yet this week" in _glance(site.web.get("/").text)


def test_balance_page_shows_the_late_work_line_only_after_the_owner_turns_it_on(site: Site) -> None:

    assert "ended after 22:00" not in site.web.get("/balance").text.replace(
        "Also show one line counting work blocks that ended after 22:00 this week", ""
    )
    resp = site.web.post("/balance/late-work", {"late_work": "on"})
    assert resp.status_code == 303 and store.late_work_enabled(site.db)
    html = site.web.get("/balance").text
    assert "0 work blocks ended after 22:00 this week." in html
    site.web.post("/balance/late-work", {})
    assert "work blocks ended after" not in site.web.get("/balance").text
