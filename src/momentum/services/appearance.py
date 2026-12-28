"""Appearance choices: theme, accent colour, density, text size, motion, keyboard shortcuts and the Today cards.

Everything is stored in the app's own settings table (`ui_appearance`, `ui_cards`), never in the browser. The
server writes the choices onto the `<html>` element as data attributes and serves the accent colours as a small
same-origin stylesheet (`/theme.css`), so the strict Content-Security-Policy (no inline styles or scripts) holds.

Colours are checked with the WCAG 2.x relative-luminance formula. Body text must reach 4.5:1 in every theme; an accent
colour is used for two things only: a button background (with a computed white or near-black label that always
reaches 4.5:1) and link text (the accent is darkened or lightened until it reaches 4.5:1 on the page and the cards).
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from momentum.db import repo
from momentum.db.connection import write_tx

__all__ = [
    "ACCENTS",
    "CARDS",
    "DENSITIES",
    "MIN_ACCENT_CONTRAST",
    "MIN_TEXT_CONTRAST",
    "PALETTES",
    "TEXT_SIZES",
    "THEMES",
    "Appearance",
    "FieldError",
    "accent_roles",
    "contrast",
    "css_text",
    "etag",
    "get",
    "luminance",
    "move_card",
    "parse_hex",
    "reset",
    "save",
    "save_cards",
]

KEY = "ui_appearance"
CARDS_KEY = "ui_cards"
MIN_TEXT_CONTRAST = 4.5
MIN_ACCENT_CONTRAST = 3.0
"""WCAG non-text contrast: the accent shape (a button, a focus ring) must stand out from the page by at least this."""

THEMES = (
    ("auto", "Follow my system"),
    ("light", "Light"),
    ("dark", "Dark"),
    ("contrast", "High contrast"),
)
DENSITIES = (("comfortable", "Comfortable"), ("compact", "Compact"))
TEXT_SIZES = (("small", "Small"), ("medium", "Medium"), ("large", "Large"))

PALETTES: dict[str, dict[str, str]] = {
    "light": {"bg": "#fbfbf8", "card": "#ffffff", "fg": "#1d1d1b", "muted": "#55554f"},
    "dark": {"bg": "#17181a", "card": "#1f2023", "fg": "#ececea", "muted": "#b0b0a8"},
    "contrast": {"bg": "#000000", "card": "#000000", "fg": "#ffffff", "muted": "#ffffff"},
}
"""The page colours of each theme. A test checks that app.css holds exactly these values."""

ACCENTS: dict[str, tuple[str, str, str]] = {
    # id: (label, colour on the light theme, colour on the dark theme)
    "blue": ("Blue", "#1a5f8a", "#7ab8e0"),
    "green": ("Green", "#2a6f3b", "#7fd197"),
    "purple": ("Purple", "#6a3fa0", "#c3a6f0"),
    "orange": ("Orange", "#a3470a", "#f0a868"),
    "rose": ("Rose", "#a8325a", "#f0a0be"),
    "teal": ("Teal", "#0d6b66", "#6fd3cc"),
}
DEFAULT_ACCENT = "blue"

CARDS: tuple[tuple[str, str], ...] = (
    ("adjustments", "Suggested adjustments"),
    ("load", "Today's load"),
    ("matters", "What matters today"),
    ("balance", "Balance this week"),
    ("bottlenecks", "Bottlenecks"),
    ("planned", "Planned and due"),
    ("reminders", "Reminders today"),
)
CARD_IDS = tuple(c for c, _ in CARDS)

_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


class FieldError(ValueError):
    """A form problem that names the field it belongs to."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name


# --------------------------------------------------------------------------- colour maths


def parse_hex(value: str) -> str:
    """`#rrggbb` in lower case. Raises ValueError with a plain message for anything else."""
    text = (value or "").strip()
    if text and not text.startswith("#") and re.fullmatch(r"[0-9a-fA-F]{6}", text):
        text = "#" + text
    if not _HEX.match(text):
        raise ValueError("Enter a colour as # followed by six hex digits, for example #1a5f8a.")
    return text.lower()


def _rgb(colour: str) -> tuple[int, int, int]:
    return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)


def luminance(colour: str) -> float:
    """WCAG relative luminance of `#rrggbb`."""

    def lin(channel: int) -> float:
        s = channel / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(colour)
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _mix(colour: str, toward: str, amount: float) -> str:
    c, t = _rgb(colour), _rgb(toward)
    return "#" + "".join(f"{round(a + (b - a) * amount):02x}" for a, b in zip(c, t, strict=True))


def accent_roles(accent: str, theme: str) -> dict[str, str]:
    """The three colours made from one accent: `accent` (button background), `accent-fg` (its label), `accent-text`."""
    pal = PALETTES[theme]
    label = "#ffffff" if contrast(accent, "#ffffff") >= contrast(accent, "#101214") else "#101214"
    text = accent
    for step in range(21):
        text = _mix(accent, pal["fg"], step * 0.05)
        if min(contrast(text, pal["bg"]), contrast(text, pal["card"])) >= MIN_TEXT_CONTRAST:
            break
    return {"accent": accent, "accent-fg": label, "accent-text": text}


def _themes_in_use(theme: str) -> tuple[str, ...]:
    return ("light", "dark") if theme == "auto" else (theme,) if theme in ("light", "dark") else ()


def check_custom_accent(accent: str, theme: str) -> None:
    """Reject a custom accent that would barely show against the page of any theme in use. Plain message."""
    for name in _themes_in_use(theme):
        ratio = contrast(accent, PALETTES[name]["bg"])
        if ratio < MIN_ACCENT_CONTRAST:
            label = dict(THEMES)[name]
            raise FieldError(
                "custom_accent",
                f"{accent} is too close to the {label} page colour (contrast {ratio:.1f}:1, at least "
                f"{MIN_ACCENT_CONTRAST:g}:1 is needed). Pick a stronger colour.",
            )


# --------------------------------------------------------------------------- the stored choices


@dataclass(frozen=True)
class Appearance:
    theme: str = "auto"
    accent: str = DEFAULT_ACCENT
    custom_accent: str = ""
    density: str = "comfortable"
    text_size: str = "medium"
    reduced_motion: bool = False
    shortcuts: bool = False
    card_order: tuple[str, ...] = CARD_IDS
    card_hidden: frozenset[str] = field(default_factory=frozenset)

    @property
    def accent_for(self) -> dict[str, str]:
        """The accent colour of the light and the dark theme."""
        if self.custom_accent:
            return {"light": self.custom_accent, "dark": self.custom_accent}
        _, light, dark = ACCENTS[self.accent]
        return {"light": light, "dark": dark}

    @property
    def visible_cards(self) -> list[str]:
        return [c for c in self.card_order if c not in self.card_hidden]


def _choice(value: object, options: tuple[tuple[str, str], ...], default: str) -> str:
    return value if isinstance(value, str) and value in dict(options) else default


def _order(raw: object) -> tuple[str, ...]:
    seen: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str) and item in CARD_IDS and item not in seen:
            seen.append(item)
    return tuple(seen + [c for c in CARD_IDS if c not in seen])


def get(db: sqlite3.Connection) -> Appearance:
    """The saved choices; anything missing or damaged falls back to the default."""
    raw = repo.get_setting(db, KEY, {})
    raw = raw if isinstance(raw, dict) else {}
    cards = repo.get_setting(db, CARDS_KEY, {})
    cards = cards if isinstance(cards, dict) else {}
    accent = raw.get("accent")
    custom = ""
    if isinstance(raw.get("custom_accent"), str):
        try:
            custom = parse_hex(raw["custom_accent"])
        except ValueError:
            custom = ""
    hidden = cards.get("hidden")
    return Appearance(
        theme=_choice(raw.get("theme"), THEMES, "auto"),
        accent=accent if isinstance(accent, str) and accent in ACCENTS else DEFAULT_ACCENT,
        custom_accent=custom,
        density=_choice(raw.get("density"), DENSITIES, "comfortable"),
        text_size=_choice(raw.get("text_size"), TEXT_SIZES, "medium"),
        reduced_motion=raw.get("reduced_motion") is True,
        shortcuts=raw.get("shortcuts") is True,
        card_order=_order(cards.get("order")),
        card_hidden=frozenset(h for h in hidden if h in CARD_IDS) if isinstance(hidden, list) else frozenset(),
    )


def save(db: sqlite3.Connection, form: dict[str, str], *, now: datetime) -> Appearance:
    """Validate the Appearance form and store it. Raises FieldError (nothing is saved) for a bad value."""
    theme = form.get("theme", "auto")
    if theme not in dict(THEMES):
        raise FieldError("theme", "Choose one of the listed themes.")
    density = form.get("density", "comfortable")
    if density not in dict(DENSITIES):
        raise FieldError("density", "Choose Comfortable or Compact.")
    size = form.get("text_size", "medium")
    if size not in dict(TEXT_SIZES):
        raise FieldError("text_size", "Choose Small, Medium or Large.")
    accent = form.get("accent", DEFAULT_ACCENT)
    custom = ""
    if accent == "custom":
        try:
            custom = parse_hex(form.get("custom_accent", ""))
        except ValueError as exc:
            raise FieldError("custom_accent", str(exc)) from exc
        check_custom_accent(custom, theme)
        accent = DEFAULT_ACCENT
    elif accent not in ACCENTS:
        raise FieldError("accent", "Choose one of the listed accent colours.")
    value = {
        "theme": theme,
        "accent": accent,
        "custom_accent": custom,
        "density": density,
        "text_size": size,
        "reduced_motion": form.get("reduced_motion") == "on",
        "shortcuts": form.get("shortcuts") == "on",
    }
    with write_tx(db):
        repo.set_setting(db, KEY, value, int(now.timestamp()))
    return get(db)


def move_card(order: tuple[str, ...], card: str, direction: str) -> tuple[str, ...]:
    items = list(order)
    if card not in items or direction not in ("up", "down"):
        raise FieldError("card", "That card does not exist.")
    i = items.index(card)
    j = i - 1 if direction == "up" else i + 1
    if 0 <= j < len(items):
        items[i], items[j] = items[j], items[i]
    return tuple(items)


def save_cards(db: sqlite3.Connection, action: str, card: str, *, now: datetime) -> Appearance:
    """`up` / `down` move a card, `hide` / `show` toggle it. Unknown input raises FieldError."""
    current = get(db)
    order, hidden = current.card_order, set(current.card_hidden)
    if action in ("up", "down"):
        order = move_card(order, card, action)
    elif action in ("hide", "show") and card in CARD_IDS:
        (hidden.add if action == "hide" else hidden.discard)(card)
    else:
        raise FieldError("card", "That card action is not known.")
    with write_tx(db):
        repo.set_setting(db, CARDS_KEY, {"order": list(order), "hidden": sorted(hidden)}, int(now.timestamp()))
    return get(db)


def reset(db: sqlite3.Connection) -> None:
    """Back to the defaults: remove every saved appearance choice."""
    with write_tx(db):
        db.execute("DELETE FROM settings WHERE key IN (?, ?)", (KEY, CARDS_KEY))


# --------------------------------------------------------------------------- /theme.css


def _block(selector: str, roles: dict[str, str]) -> str:
    body = "".join(f"--{k}:{v};" for k, v in roles.items())
    return f"{selector}{{{body}}}"


def css_text(a: Appearance) -> str:
    """The per-person accent variables. Contains only values built from validated choices, never free text."""
    light = accent_roles(a.accent_for["light"], "light")
    dark = accent_roles(a.accent_for["dark"], "dark")
    return (
        "/* Generated from your Appearance settings. */\n"
        + _block(":root", light)
        + "\n"
        + _block(':root[data-theme="light"]', light)
        + "\n"
        + _block(':root[data-theme="dark"]', dark)
        + "\n@media (prefers-color-scheme: dark){"
        + _block(':root[data-theme="auto"]', dark)
        + "}\n"
    )


def etag(a: Appearance) -> str:
    return '"' + hashlib.sha256(css_text(a).encode()).hexdigest()[:16] + '"'
