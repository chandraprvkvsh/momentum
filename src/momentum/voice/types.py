"""Voice types: transcript segments, the `Transcriber` interface and the errors every layer shares.

Errors carry a `public` message that is safe to show: it never contains audio, a transcript, a path or the text
of an underlying exception.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = [
    "AudioInvalid",
    "Busy",
    "EngineError",
    "ModelMissing",
    "Segment",
    "Timeout",
    "Transcriber",
    "Transcript",
    "VoiceError",
    "VoiceStatus",
]


@dataclass(frozen=True, slots=True)
class Segment:
    start: float
    end: float
    text: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0
    compression_ratio: float = 1.0


@dataclass(frozen=True, slots=True)
class Transcript:
    segments: tuple[Segment, ...]
    duration_s: float = 0.0
    language: str = "en"

    @property
    def text(self) -> str:
        return " ".join(s.text.strip() for s in self.segments if s.text.strip())


@dataclass(frozen=True, slots=True)
class VoiceStatus:
    available: bool
    message: str


class VoiceError(Exception):
    """Base class. `status` is the HTTP status, `code` a stable machine name, `public` the text for the person."""

    status = 500
    code = "error"

    def __init__(self, public: str) -> None:
        super().__init__(self.code)
        self.public = public


class AudioInvalid(VoiceError):
    def __init__(self, code: str, status: int, public: str) -> None:
        self.code = code
        self.status = status
        super().__init__(public)


class ModelMissing(VoiceError):
    status = 503
    code = "model_missing"


class EngineError(VoiceError):
    status = 500
    code = "engine_error"


class Busy(VoiceError):
    status = 429
    code = "busy"

    def __init__(self, public: str = "One at a time: wait for the current recording to finish.") -> None:
        super().__init__(public)


class Timeout(VoiceError):
    status = 504
    code = "timeout"

    def __init__(self, public: str = "That took too long, so it was stopped. Try a shorter recording.") -> None:
        super().__init__(public)


class Transcriber(Protocol):
    """Turns an audio file into segments. Implementations must not keep, copy or log the audio."""

    def transcribe(self, path: Path, *, max_seconds: float) -> Transcript: ...

    def status(self) -> VoiceStatus: ...


SegmentList = Sequence[Segment]
