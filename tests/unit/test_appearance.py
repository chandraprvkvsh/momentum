"""Design tokens: colour maths, WCAG contrast of every theme and accent, validation, stored choices."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from momentum.db import connection, migrate
from momentum.services import appearance as ap

NOW = datetime(2027, 1, 12, 12, 0, tzinfo=UTC)
_STATIC = Path(ap.__file__).resolve().parents[1] / "web" / "static"
CSS = (_STATIC / "suite-tokens.css").read_text(encoding="utf-8") + (_STATIC / "app.css").read_text(encoding="utf-8")


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    conn = connection.connect(tmp_path / "a.db")
    migrate.migrate(conn, backups_dir=tmp_path / "bk", now=NOW)
    return conn


def test_known_contrast_values() -> None:
    assert ap.contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert ap.contrast("#777777", "#777777") == pytest.approx(1.0)
    assert ap.luminance("#ffffff") == pytest.approx(1.0)
    assert ap.contrast("#767676", "#ffffff") == pytest.approx(4.54, abs=0.02)  # the well-known AA grey


def test_body_text_reaches_aa_in_every_theme() -> None:
    for name, pal in ap.PALETTES.items():
        for fg in ("fg", "muted"):
            for bg in ("bg", "card"):
                assert ap.contrast(pal[fg], pal[bg]) >= ap.MIN_TEXT_CONTRAST, (name, fg, bg)
    assert ap.contrast(ap.PALETTES["contrast"]["fg"], ap.PALETTES["contrast"]["bg"]) >= 7


@pytest.mark.parametrize("key", list(ap.ACCENTS))
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_preset_gives_readable_links_and_button_labels(key: str, theme: str) -> None:
    _label, light, dark = ap.ACCENTS[key]
    roles = ap.accent_roles(light if theme == "light" else dark, theme)
    pal = ap.PALETTES[theme]
    assert ap.contrast(roles["accent-text"], pal["bg"]) >= ap.MIN_TEXT_CONTRAST
    assert ap.contrast(roles["accent-text"], pal["card"]) >= ap.MIN_TEXT_CONTRAST
    assert ap.contrast(roles["accent-fg"], roles["accent"]) >= ap.MIN_TEXT_CONTRAST
    assert ap.contrast(roles["accent"], pal["bg"]) >= ap.MIN_ACCENT_CONTRAST


def test_any_custom_colour_gets_a_readable_label_and_link() -> None:
    for colour in ("#ff00ff", "#00ff00", "#808080", "#123456", "#ffff00", "#0000ff"):
        for theme in ("light", "dark"):
            roles = ap.accent_roles(colour, theme)
            pal = ap.PALETTES[theme]
            assert ap.contrast(roles["accent-fg"], colour) >= 4.5
            assert ap.contrast(roles["accent-text"], pal["bg"]) >= 4.5


def _css_block(selector: str) -> dict[str, str]:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert match, selector
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-f]{6})", match.group(1)))


def test_python_palettes_match_app_css() -> None:
    selectors = {
        "light": ':root, :root[data-theme="light"]',
        "dark": ':root[data-theme="dark"]',
        "contrast": ':root[data-theme="contrast"]',
    }
    for name, pal in ap.PALETTES.items():
        block = _css_block(selectors[name])
        for token, value in pal.items():
            assert block[token] == value, (name, token)


def test_accent_swatch_classes_match_the_presets() -> None:
    for key, (_label, light, _dark) in ap.ACCENTS.items():
        assert re.search(rf"\.sw-{key} \{{ background: {light}; \}}", CSS), key


def test_parse_hex() -> None:
    assert ap.parse_hex("#1A5F8A") == "#1a5f8a"
    assert ap.parse_hex(" 1a5f8a ") == "#1a5f8a"
    for bad in ("", "#12345", "#1234567", "red", "#gggggg", "url(x)", "#123456;}"):
        with pytest.raises(ValueError, match="six hex digits"):
            ap.parse_hex(bad)


def test_save_rejects_low_contrast_custom_accent_with_plain_message(db: sqlite3.Connection) -> None:
    with pytest.raises(ap.FieldError) as exc:
        ap.save(db, {"theme": "light", "accent": "custom", "custom_accent": "#ffff66"}, now=NOW)
    assert exc.value.field == "custom_accent" and "Light page colour" in str(exc.value) and "3:1" in str(exc.value)
    assert ap.get(db) == ap.Appearance(), "nothing was saved"


def test_auto_theme_checks_both_light_and_dark(db: sqlite3.Connection) -> None:
    with pytest.raises(ap.FieldError, match="Dark page colour"):
        ap.save(db, {"theme": "auto", "accent": "custom", "custom_accent": "#202020"}, now=NOW)
    with pytest.raises(ap.FieldError, match="Light page colour"):
        ap.save(db, {"theme": "auto", "accent": "custom", "custom_accent": "#f0f0a0"}, now=NOW)
    saved = ap.save(db, {"theme": "auto", "accent": "custom", "custom_accent": "#2e8b57"}, now=NOW)
    assert saved.custom_accent == "#2e8b57"


def test_high_contrast_ignores_the_accent_check(db: sqlite3.Connection) -> None:
    saved = ap.save(db, {"theme": "contrast", "accent": "custom", "custom_accent": "#ffff66"}, now=NOW)
    assert saved.theme == "contrast"


@pytest.mark.parametrize(
    ("field", "value"),
    [("theme", "neon"), ("density", "tiny"), ("text_size", "huge"), ("accent", "lime")],
)
def test_unknown_choices_are_refused_by_field(db: sqlite3.Connection, field: str, value: str) -> None:
    form = {"theme": "light", "accent": "blue", "density": "compact", "text_size": "small", field: value}
    with pytest.raises(ap.FieldError) as exc:
        ap.save(db, form, now=NOW)
    assert exc.value.field == field


def test_round_trip_and_defaults(db: sqlite3.Connection) -> None:
    assert ap.get(db) == ap.Appearance()
    saved = ap.save(
        db,
        {"theme": "dark", "accent": "teal", "density": "compact", "text_size": "large", "reduced_motion": "on",
         "shortcuts": "on"},
        now=NOW,
    )  # fmt: skip
    assert (saved.theme, saved.accent, saved.density, saved.text_size) == ("dark", "teal", "compact", "large")
    assert saved.reduced_motion and saved.shortcuts
    ap.reset(db)
    assert ap.get(db) == ap.Appearance()
    assert ap.Appearance().shortcuts is False and ap.Appearance().reduced_motion is False


def test_damaged_stored_values_fall_back(db: sqlite3.Connection) -> None:
    from momentum.db import repo

    repo.set_setting(db, ap.KEY, {"theme": ["x"], "accent": 3, "custom_accent": "javascript:1", "density": None}, 1)
    repo.set_setting(db, ap.CARDS_KEY, {"order": ["nope", "load", "load"], "hidden": "all"}, 1)
    got = ap.get(db)
    assert got.theme == "auto" and got.accent == "blue" and got.custom_accent == "" and got.density == "comfortable"
    assert got.card_order[0] == "load" and set(got.card_order) == set(ap.CARD_IDS) and got.card_hidden == frozenset()


def test_cards_move_hide_and_show(db: sqlite3.Connection) -> None:
    first = ap.get(db).card_order
    moved = ap.save_cards(db, "down", first[0], now=NOW)
    assert moved.card_order[:2] == (first[1], first[0])
    assert ap.save_cards(db, "up", first[0], now=NOW).card_order == first
    assert ap.save_cards(db, "up", first[0], now=NOW).card_order == first, "moving the top card up is a no-op"
    hidden = ap.save_cards(db, "hide", "load", now=NOW)
    assert "load" not in hidden.visible_cards and "load" in hidden.card_order
    assert "load" in ap.save_cards(db, "show", "load", now=NOW).visible_cards
    for action, card in (("sideways", "load"), ("up", "nope"), ("hide", "nope")):
        with pytest.raises(ap.FieldError):
            ap.save_cards(db, action, card, now=NOW)


def test_css_text_holds_only_validated_values_and_a_stable_etag() -> None:
    a = ap.Appearance(custom_accent="#2e8b57")
    css = ap.css_text(a)
    assert re.fullmatch(
        r"(?:[^<>{}]|\{[^{}]*\})*", css.replace("@media (prefers-color-scheme: dark){", "").replace("}}", "}")
    )
    assert "#2e8b57" in css and "url(" not in css and "@import" not in css
    assert ap.etag(a) == ap.etag(ap.Appearance(custom_accent="#2e8b57"))
    assert ap.etag(a) != ap.etag(ap.Appearance())
