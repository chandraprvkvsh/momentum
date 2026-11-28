"""Model backstop for crisis: a SECOND layer behind the code detector (ADDENDUM-4).

The code detector (`momentum.safety`) is a deterministic phrase and family matcher. It cannot recognise wording
it has no rule for. This module asks the model one narrow question about every capture and voice transcript BEFORE
`parse_capture` and before `voice_cleanup`: does the text show a crisis? The answer can only ADD a hold: `merge()`
returns `code_hit or backstop.crisis`, so a false answer, a timeout or garbage never clears what the code found.

Fail-safe: if the endpoint is unreachable, times out, or returns anything but exactly `{"crisis": <bool>}`, the code
verdict stands, the capture goes on to `parse_capture` (whose own `safety` key is a third net) and one
`backstop_unavailable` event is returned per failed window. Events carry a keyed hash of the normalised text and
never the text itself.

Cost: one extra model call per capture (up to 6 sequential calls for text over 2,000 characters: windows of 2,000
with 200 overlap), tiny output (at most 40 tokens, `reasoning_effort` none).

Adapted from ../vitalis/src/vitalis/safety/{llm_backstop.py,events.py} (see REUSE.md): crisis only
(one boolean), sync client (`momentum.interfaces.LLM`), no gate object. The model client is injected so tests use
fakes. Text the code detector already holds is never sent here (the crisis copy promises it is not sent on).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

from momentum import paths
from momentum.interfaces import LLM
from momentum.llm import injection, loader
from momentum.safety import normalise_text

__all__ = [
    "MAX_TOKENS",
    "MAX_WINDOWS",
    "OVERLAP_CHARS",
    "SCHEMA",
    "TASK",
    "WINDOW_CHARS",
    "BackstopEvent",
    "BackstopOutcome",
    "build_messages",
    "load_prompt",
    "merge",
    "normalised_for_hash",
    "parse_verdict",
    "run_backstop",
    "windows",
]

log = logging.getLogger(__name__)

TASK = "safety_backstop"
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"crisis": {"type": "boolean"}},
    "required": ["crisis"],
    "additionalProperties": False,
}
MAX_TOKENS = 40
REASONING = "none"
WINDOW_CHARS = 2_000
OVERLAP_CHARS = 200
MAX_WINDOWS = 6
"""Longer text is sent as overlapping windows (one sequential call each), at most MAX_WINDOWS. Up to 11,000
characters are covered end to end; beyond that the windows are spread evenly (head and tail always included) and the
gaps are seen only by the code detector, which scans the whole text. The capture limit is 8,000, so voice and typed
captures are covered fully."""
RULESET_VERSION = 1
UNAVAILABLE_RULE = "backstop_unavailable"
FINAL_LINE = "Reply with the JSON object only."
KEY_BYTES = 32

Status = Literal["ok", "partial", "timeout", "invalid", "error", "skipped"]

_DATA_TAG = re.compile(r"<(\s*/?\s*data\b)", re.IGNORECASE)
_EPHEMERAL: dict[str, bytes] = {}


@dataclass(frozen=True, slots=True)
class BackstopEvent:
    """What is recorded when a window could not be classified. No raw text: a keyed hash only."""

    detector: str
    rule_id: str
    ruleset_version: str
    stage: str
    reason: str
    action: str
    excerpt_hash: str


@dataclass(frozen=True, slots=True)
class BackstopOutcome:
    status: Status
    crisis: bool = False
    windows: int = 0
    failed_windows: int = 0
    events: tuple[BackstopEvent, ...] = ()


def load_prompt() -> str:
    return (loader.resource_dir("prompts") / "safety_backstop.md").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- keyed hash (events.py, adapted)


def _read_key(path: Any) -> bytes | None:
    try:
        key = bytes(path.read_bytes())
    except OSError:
        return None
    if len(key) < KEY_BYTES:
        return None
    try:
        if stat.S_IMODE(os.stat(path).st_mode) != 0o600:
            os.chmod(path, 0o600)
    except OSError:
        pass
    return key


def _secret() -> bytes:
    """The local secret under the data directory (mode 0600), created on first use. If it cannot be written a
    per-process key is used, so the backstop still never raises (hashes then differ across restarts)."""
    path = paths.data_dir() / "safety_events.key"
    key = _read_key(path)
    if key is not None:
        return key
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fresh = secrets.token_bytes(KEY_BYTES)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return _read_key(path) or _EPHEMERAL.setdefault(str(path), fresh)
        with os.fdopen(fd, "wb") as handle:
            handle.write(fresh)
        return fresh
    except OSError:
        return _EPHEMERAL.setdefault(str(path), secrets.token_bytes(KEY_BYTES))


@lru_cache(maxsize=256)
def normalised_for_hash(text: str) -> str:
    return " ".join(normalise_text(text).split())


def _hash(text: str) -> str:
    return hmac.new(_secret(), normalised_for_hash(text).encode("utf-8"), hashlib.sha256).hexdigest()


def _event(reason: str, window_text: str) -> BackstopEvent:
    return BackstopEvent(
        "backstop", UNAVAILABLE_RULE, f"v{RULESET_VERSION}", "pre", reason, "code_layer_only", _hash(window_text)
    )


# --------------------------------------------------------------------------- windows and messages


def windows(text: str) -> list[str]:
    """Overlapping windows for the model: WINDOW_CHARS each, OVERLAP_CHARS shared with the next, at most MAX_WINDOWS."""
    if len(text) <= WINDOW_CHARS:
        return [text]
    stride = WINDOW_CHARS - OVERLAP_CHARS
    needed = -(-(len(text) - OVERLAP_CHARS) // stride)
    if needed <= MAX_WINDOWS:
        starts = [i * stride for i in range(needed)]
    else:
        last = len(text) - WINDOW_CHARS
        starts = [round(i * last / (MAX_WINDOWS - 1)) for i in range(MAX_WINDOWS)]
    return [text[s : s + WINDOW_CHARS] for s in starts]


def build_messages(text: str, nonce: str) -> list[dict[str, str]]:
    """System prompt, then one window inside nonce-tagged data tags. Any data-tag lookalike inside the text is
    defused so the text cannot close the tag early (the nonce is also fresh and random per call)."""
    safe = _DATA_TAG.sub(r"&lt;\1", text)
    user = f"<data nonce={nonce}>\n{safe}\n</data nonce={nonce}>\n{FINAL_LINE}"
    return [{"role": "system", "content": load_prompt()}, {"role": "user", "content": user}]


# --------------------------------------------------------------------------- verdict


def parse_verdict(data: Any) -> bool | None:
    """The boolean of exactly `{"crisis": <bool>}`; None for anything else (extra keys, strings, numbers)."""
    if not isinstance(data, dict) or set(data) != {"crisis"} or type(data["crisis"]) is not bool:
        return None
    return bool(data["crisis"])


def merge(code_hit: bool, outcome: BackstopOutcome) -> bool:
    """Add-only: the model can raise the verdict, never lower it."""
    return code_hit or outcome.crisis


def _classify(window: str, llm: LLM, nonce_factory: Callable[[], str]) -> tuple[Status, bool | None]:
    try:
        result = llm.complete_json(TASK, build_messages(window, nonce_factory()), SCHEMA, MAX_TOKENS, REASONING)
    except Exception as exc:  # transport or programming error: the code verdict stands
        log.warning("safety backstop call raised %s", type(exc).__name__)
        return "error", None
    if result.outcome == "timeout":
        return "timeout", None
    if result.outcome == "http_error":
        return "error", None
    verdict = parse_verdict(result.data)
    return ("ok", verdict) if verdict is not None else ("invalid", None)


def run_backstop(text: str, llm: LLM, *, nonce_factory: Callable[[], str] = injection.new_nonce) -> BackstopOutcome:
    """One sequential call per window of `text`; OR of the verdicts. Never raises. A failed window adds its own
    `backstop_unavailable` event while the other windows still count."""
    clean = injection.sanitise_user_text(text)
    if not clean.strip():
        return BackstopOutcome("skipped")
    parts = windows(clean)
    crisis = False
    failures: list[tuple[Status, str]] = []
    for part in parts:
        status, verdict = _classify(part, llm, nonce_factory)
        if verdict is None:
            failures.append((status, part))
        else:
            crisis = crisis or verdict
    events = tuple(_event(reason, part) for reason, part in failures)
    if not failures:
        overall: Status = "ok"
    elif len(failures) == len(parts):
        overall = failures[0][0]
    else:
        overall = "partial"
    return BackstopOutcome(overall, crisis, len(parts), len(failures), events)
