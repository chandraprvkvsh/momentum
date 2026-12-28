"""Upload checks that run before any byte is decoded: size, content type, magic bytes, WAV duration."""

from __future__ import annotations

import io
import wave
from struct import error as struct_error

from momentum.voice.types import AudioInvalid

__all__ = ["MAX_BYTES", "MAX_SECONDS", "content_type_for", "detect_kind", "kind_for_content_type", "validate_upload"]

MAX_BYTES = 5 * 1024 * 1024
MAX_SECONDS = 120

_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}
_CANONICAL = {"webm": "audio/webm", "ogg": "audio/ogg", "mp4": "audio/mp4", "wav": "audio/wav"}


def content_type_for(kind: str) -> str:
    return _CANONICAL[kind]


def detect_kind(head: bytes) -> str | None:
    """The container named by the magic bytes, or None."""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "mp4"
    return None


def kind_for_content_type(content_type: str) -> str | None:
    base = content_type.split(";", 1)[0].strip().lower()
    return _TYPES.get(base)


def _wav_seconds(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            rate = w.getframerate()
            if rate <= 0:
                raise AudioInvalid("wrong_type", 415, "That is not a readable audio file.")
            return w.getnframes() / rate
    except (wave.Error, EOFError, RuntimeError, struct_error) as exc:
        raise AudioInvalid("wrong_type", 415, "That is not a readable audio file.") from exc


def validate_upload(
    data: bytes, content_type: str, *, max_bytes: int = MAX_BYTES, max_seconds: int = MAX_SECONDS
) -> str:
    """Return the container kind or raise `AudioInvalid`. Order: empty, size, type, magic, duration."""
    if not data:
        raise AudioInvalid("empty", 400, "Nothing was recorded.")
    if len(data) > max_bytes:
        raise AudioInvalid(
            "too_large", 413, f"That recording is too large (the limit is {max_bytes // (1024 * 1024)} MB)."
        )
    declared = kind_for_content_type(content_type)
    if declared is None:
        raise AudioInvalid("wrong_type", 415, "That file type is not accepted. Send a short audio recording.")
    actual = detect_kind(data[:16])
    if actual is None or actual != declared:
        raise AudioInvalid("wrong_type", 415, "That file does not look like the audio type it claims to be.")
    if actual == "wav" and _wav_seconds(data) > max_seconds:
        raise AudioInvalid("too_long", 413, f"That recording is longer than {max_seconds} seconds.")
    return actual
