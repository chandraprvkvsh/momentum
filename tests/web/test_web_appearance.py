"""Settings > Appearance: every setting, /theme.css, the CSP, the Today cards, reset and no-JavaScript behaviour."""

from __future__ import annotations

import re

from webhelpers import Site

from momentum.services import appearance
from momentum.web.security import CSP

HTML_ATTR = re.compile(r"<html\b([^>]*)>")


def html_attrs(body: str) -> dict[str, str]:
    match = HTML_ATTR.search(body)
    assert match
    return dict(re.findall(r'([a-z-]+)="([^"]*)"', match.group(1)))


def section_order(body: str) -> list[str]:
    return re.findall(r'<h2 id="([a-z]+)-h">', body)


def test_defaults_are_set_on_every_page(site: Site) -> None:
    attrs = html_attrs(site.web.get("/").text)
    assert attrs["data-theme"] == "auto" and attrs["data-density"] == "comfortable"
    assert attrs["data-text"] == "medium" and attrs["data-motion"] == "system" and attrs["data-shortcuts"] == "off"


def test_appearance_page_lists_every_setting(site: Site) -> None:
    page = site.web.get("/settings/appearance")
    assert page.status_code == 200
    body = page.text
    for needle in (
        "Follow my system",
        "High contrast",
        "Compact",
        "Large",
        "Always reduce motion",
        "keyboard shortcuts",
        "Reset to defaults",
        "Cards on Today",
        "custom_accent",
    ):
        assert needle in body, needle
    for key in appearance.ACCENTS:
        assert f'value="{key}"' in body


def test_each_choice_is_saved_and_applied(site: Site) -> None:
    form = {
        "theme": "dark",
        "accent": "teal",
        "density": "compact",
        "text_size": "large",
        "reduced_motion": "on",
        "shortcuts": "on",
    }
    resp = site.web.post("/settings/appearance", form)
    assert resp.status_code == 303
    attrs = html_attrs(site.web.get("/reminders").text)
    assert attrs == {
        "lang": "en",
        "data-theme": "dark",
        "data-density": "compact",
        "data-text": "large",
        "data-motion": "reduce",
        "data-shortcuts": "on",
    }
    again = site.web.get("/settings/appearance").text
    assert 'name="theme" value="dark" checked' in again and 'name="accent" value="teal" checked' in again
    assert 'name="reduced_motion" value="on" checked' in again


def test_high_contrast_theme(site: Site) -> None:
    site.web.post(
        "/settings/appearance", {"theme": "contrast", "accent": "blue", "density": "comfortable", "text_size": "medium"}
    )
    assert html_attrs(site.web.get("/").text)["data-theme"] == "contrast"


def test_theme_css_is_served_with_etag_and_revalidates(site: Site) -> None:
    resp = site.web.get("/theme.css")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/css")
    assert "--accent:" in resp.text and "--accent-text:" in resp.text
    tag = resp.headers["etag"]
    assert "no-cache" in resp.headers["cache-control"]
    assert site.web.get("/theme.css", headers={"If-None-Match": tag}).status_code == 304
    site.web.post(
        "/settings/appearance",
        {
            "theme": "light",
            "accent": "custom",
            "custom_accent": "#2e8b57",
            "density": "comfortable",
            "text_size": "medium",
        },
    )
    changed = site.web.get("/theme.css", headers={"If-None-Match": tag})
    assert changed.status_code == 200 and "#2e8b57" in changed.text and changed.headers["etag"] != tag


def test_theme_css_and_pages_obey_the_csp(site: Site) -> None:
    resp = site.web.get("/theme.css")
    assert resp.headers["content-security-policy"] == CSP
    assert "style-src 'self'" in CSP and "unsafe-inline" not in CSP
    for path in ("/settings/appearance", "/settings/notifications", "/"):
        body = site.web.get(path).text
        assert 'href="/theme.css"' in body
        assert not re.search(r"<style\b", body, flags=re.I), path
        assert not re.search(r"\sstyle\s*=", body, flags=re.I), path
        assert not re.search(r"\son[a-z]+\s*=", body, flags=re.I), path
        for tag in re.findall(r"<script\b[^>]*>", body, flags=re.I):
            assert re.search(r"\bsrc=", tag), path


def test_invalid_custom_colour_names_the_field_keeps_the_input_and_saves_nothing(site: Site) -> None:
    resp = site.web.post(
        "/settings/appearance",
        {"theme": "light", "accent": "custom", "custom_accent": "#fffff0", "density": "compact", "text_size": "large"},
    )
    assert resp.status_code == 400
    assert 'id="form-error"' in resp.text and "too close to the Light page colour" in resp.text
    assert 'value="#fffff0"' in resp.text and 'name="density" value="compact" checked' in resp.text
    assert html_attrs(site.web.get("/").text)["data-density"] == "comfortable", "nothing was saved"
    bad = site.web.post(
        "/settings/appearance",
        {"theme": "light", "accent": "custom", "custom_accent": "red", "density": "compact", "text_size": "large"},
    )
    assert bad.status_code == 400 and "six hex digits" in bad.text


def test_hostile_values_never_reach_the_stylesheet(site: Site) -> None:
    for value in ("#fff;}body{display:none", "url(http://x)", "</style><script>1</script>"):
        site.web.post("/settings/appearance", {"theme": "light", "accent": "custom", "custom_accent": value})
    css = site.web.get("/theme.css").text
    assert "display:none" not in css and "url(" not in css and "<" not in css


def test_unknown_theme_is_a_400_with_a_message(site: Site) -> None:
    resp = site.web.post("/settings/appearance", {"theme": "neon"})
    assert resp.status_code == 400 and "Choose one of the listed themes" in resp.text


def test_a_post_needs_the_csrf_token(site: Site) -> None:
    assert site.web.post("/settings/appearance", {"theme": "dark"}, csrf=False).status_code == 403
    assert site.web.post("/settings/appearance/reset", {}, csrf="wrong").status_code == 403


def test_keyboard_shortcuts_are_off_by_default_and_only_announced_when_on(site: Site) -> None:
    off = site.web.get("/").text
    assert "Press c" not in off and "Keyboard shortcuts are on" not in off
    site.web.post(
        "/settings/appearance",
        {"theme": "auto", "accent": "blue", "density": "comfortable", "text_size": "medium", "shortcuts": "on"},
    )
    on = site.web.get("/").text
    assert "Keyboard shortcuts are on" in on and html_attrs(on)["data-shortcuts"] == "on"
    assert "g then t" in site.web.get("/settings/appearance").text


# ------------------------------------------------------------------ Today cards


def test_today_shows_every_card_in_the_default_order(site: Site) -> None:
    body = site.web.get("/").text
    assert section_order(body) == ["load", "top", "plan", "rem"]
    for heading in ("Today's load", "What matters today", "Planned and due", "Reminders today"):
        assert heading in body


def test_cards_can_be_hidden_shown_and_reordered_with_plain_buttons(site: Site) -> None:
    site.web.post("/settings/appearance/cards", {"action": "hide", "card": "load"})
    assert "Today's load" not in site.web.get("/").text
    page = site.web.get("/settings/appearance").text
    assert re.search(r"Show<span class=\"visually-hidden\"> Today&#39;s load</span>", page)
    site.web.post("/settings/appearance/cards", {"action": "show", "card": "load"})
    assert "Today's load" in site.web.get("/").text
    before = section_order(site.web.get("/").text)
    site.web.post("/settings/appearance/cards", {"action": "down", "card": "load"})
    after = section_order(site.web.get("/").text)
    assert before == ["load", "top", "plan", "rem"] and after == ["top", "load", "plan", "rem"]


def test_hiding_every_card_says_what_to_do_next(site: Site) -> None:
    for cid, _label in appearance.CARDS:
        site.web.post("/settings/appearance/cards", {"action": "hide", "card": cid})
    body = site.web.get("/").text
    assert "All the cards on this page are hidden" in body and 'href="/settings/appearance#cards"' in body


def test_bad_card_action_is_a_friendly_error(site: Site) -> None:
    resp = site.web.post_follow("/settings/appearance/cards", {"action": "explode", "card": "load"})
    assert resp.status_code == 200 and "not known" in resp.text


def test_reset_restores_every_default(site: Site) -> None:
    site.web.post(
        "/settings/appearance",
        {"theme": "dark", "accent": "rose", "density": "compact", "text_size": "large", "shortcuts": "on"},
    )
    site.web.post("/settings/appearance/cards", {"action": "hide", "card": "load"})
    resp = site.web.post_follow("/settings/appearance/reset", {})
    assert "back to the defaults" in resp.text
    assert html_attrs(site.web.get("/").text) == {
        "lang": "en",
        "data-theme": "auto",
        "data-density": "comfortable",
        "data-text": "medium",
        "data-motion": "system",
        "data-shortcuts": "off",
    }
    assert "Today's load" in site.web.get("/").text
    assert site.db.execute("SELECT count(*) FROM settings WHERE key LIKE 'ui_%'").fetchone()[0] == 0


def test_every_appearance_control_is_a_plain_form_without_javascript(site: Site) -> None:
    body = site.web.get("/settings/appearance").text
    assert body.count('method="post"') >= 2 + 3 * len(appearance.CARDS)
    assert "onclick" not in body and "<script" not in body.replace('<script src="/static/app.js" defer>', "")
