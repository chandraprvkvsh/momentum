"""Speech-to-text engines. The implementation moved to the shared core (`_core`) (momentum._core.voice.stt); this module binds it to
this app's model setup and keeps the original names, signatures and import paths."""

from __future__ import annotations

from pathlib import Path

from momentum._core.voice.stt import LANGUAGE, SAMPLE_RATE, FakeTranscriber, decode_audio
from momentum._core.voice.stt import FasterWhisperTranscriber as _FasterWhisperTranscriber
from momentum._core.voice.stt import MAX_SECONDS as _CORE_MAX_SECONDS

from momentum.voice import model_setup
from momentum.voice.audio import MAX_SECONDS

__all__ = ["LANGUAGE", "SAMPLE_RATE", "FakeTranscriber", "FasterWhisperTranscriber", "decode_audio"]

assert MAX_SECONDS == _CORE_MAX_SECONDS, "momentum._core.voice.stt.MAX_SECONDS drifted from this app's voice.audio"

SETUP_HINT = "Voice needs a one-time setup: python -m momentum.voice.model_setup (it checks a pinned checksum)."


class FasterWhisperTranscriber(_FasterWhisperTranscriber):
    """The shared engine bound to this app's model setup and setup hint."""

    def __init__(
        self,
        model_path: Path | None = None,
        manifest: dict[str, tuple[str, int]] | None = None,
        cpu_threads: int = 2,
    ) -> None:
        super().__init__(
            model_setup,  # type: ignore[arg-type]
            app="momentum",
            setup_hint=SETUP_HINT,
            model_path=model_path,
            manifest=manifest,
            cpu_threads=cpu_threads,
        )
