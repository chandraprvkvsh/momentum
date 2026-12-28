"""Speech-to-text engines: faster-whisper (int8, CPU, VAD, English) and an injectable fake for tests.

The real engine imports faster-whisper lazily so the rest of the app works without the `voice` extra. It runs
offline only: the model must already be installed (see `model_setup`) and the offline flags are set before load.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from momentum._core.voice.types import (
    AudioInvalid,
    EngineError,
    ModelMissing,
    Segment,
    Transcript,
    VoiceStatus,
)

__all__ = ["FakeTranscriber", "FasterWhisperTranscriber", "ModelSetup"]

SAMPLE_RATE = 16000
LANGUAGE = "en"
MAX_SECONDS = 120
"""Default recording limit. Apps assert it equals their `voice.audio.MAX_SECONDS`."""


class ModelSetup(Protocol):
    """What an app's `voice/model_setup.py` provides (its model location and pinned files differ per app)."""

    PINNED_FILES: dict[str, tuple[str, int]]

    def model_dir(self) -> Path: ...

    def verify_dir(self, path: Path, manifest: dict[str, tuple[str, int]], *, quick: bool = False) -> list[str]: ...

    def apply_offline_env(self, env: Any) -> None: ...


def decode_audio(path: Path, max_seconds: float) -> Any:
    """Any container PyAV can open -> mono float32 at 16 kHz. Stops early once the audio is over the limit.

    faster-whisper's own `decode_audio` is not used: version 1.2.1 passes an option that PyAV 19 rejects.
    """
    try:
        av = importlib.import_module("av")
        np = importlib.import_module("numpy")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        chunks: list[Any] = []
        total = 0
        limit = int((max_seconds + 0.5) * SAMPLE_RATE)
        with av.open(str(path), mode="r") as container:
            if not container.streams.audio:
                raise ValueError("no audio stream")
            for frame in container.decode(audio=0):
                for piece in resampler.resample(frame):
                    chunk = piece.to_ndarray().reshape(-1)
                    chunks.append(chunk)
                    total += len(chunk)
                if total > limit:
                    break
            for piece in resampler.resample(None):
                chunks.append(piece.to_ndarray().reshape(-1))
        if not chunks:
            raise ValueError("no audio frames")
        audio = np.concatenate(chunks).astype(np.float32) / 32768.0
    except Exception:
        raise AudioInvalid("wrong_type", 415, "That audio could not be decoded.") from None
    if len(audio) / SAMPLE_RATE > max_seconds:
        raise AudioInvalid("too_long", 413, f"That recording is longer than {int(max_seconds)} seconds.")
    return audio


class FasterWhisperTranscriber:
    """Lazy, one model per process, `cpu_threads=2`. `transcribe` is called from one worker at a time.

    `model_setup` is the app's model module, `app` its package name (for the pip hint) and `setup_hint` the
    app's one-time-setup message: these are the only per-app differences.
    """

    def __init__(
        self,
        model_setup: ModelSetup,
        *,
        app: str,
        setup_hint: str,
        model_path: Path | None = None,
        manifest: dict[str, tuple[str, int]] | None = None,
        cpu_threads: int = 2,
    ) -> None:
        self._setup = model_setup
        self._app = app
        self._hint = setup_hint
        self._path = model_path
        self._manifest = manifest if manifest is not None else model_setup.PINNED_FILES
        self._threads = cpu_threads
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def model_path(self) -> Path:
        return self._path or self._setup.model_dir()

    def status(self) -> VoiceStatus:
        if importlib.util.find_spec("faster_whisper") is None:
            return VoiceStatus(
                False, f"Voice needs the speech package: pip install '{self._app}[voice]'. " + self._hint
            )
        problems = self._setup.verify_dir(self.model_path, self._manifest, quick=True)
        if problems:
            return VoiceStatus(False, self._hint)
        return VoiceStatus(True, "ready")

    def _load(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            if importlib.util.find_spec("faster_whisper") is None:
                raise ModelMissing(
                    f"Voice needs the speech package: pip install '{self._app}[voice]'. " + self._hint
                )
            problems = self._setup.verify_dir(self.model_path, self._manifest)
            if problems:
                text = "; ".join(problems)
                suffix = "" if all("missing" in p for p in problems) else f" ({text})"
                raise ModelMissing(self._hint + suffix)
            self._setup.apply_offline_env(os.environ)
            module = importlib.import_module("faster_whisper")
            try:
                self._model = module.WhisperModel(
                    str(self.model_path),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=self._threads,
                    num_workers=1,
                    local_files_only=True,
                )
            except Exception as exc:
                raise EngineError("The speech model could not be loaded.") from exc
            return self._model

    def transcribe(self, path: Path, *, max_seconds: float = MAX_SECONDS) -> Transcript:
        model = self._load()
        audio = decode_audio(path, max_seconds)
        duration = len(audio) / SAMPLE_RATE
        try:
            raw_segments, _info = model.transcribe(
                audio,
                language=LANGUAGE,
                vad_filter=True,
                beam_size=1,
                condition_on_previous_text=False,
            )
            segments = tuple(
                Segment(
                    start=float(s.start),
                    end=float(s.end),
                    text=str(s.text),
                    avg_logprob=float(s.avg_logprob),
                    no_speech_prob=float(s.no_speech_prob),
                    compression_ratio=float(s.compression_ratio),
                )
                for s in raw_segments
            )
        except Exception as exc:
            raise EngineError("The speech engine stopped unexpectedly.") from exc
        return Transcript(segments=segments, duration_s=duration, language=LANGUAGE)


class FakeTranscriber:
    """Test double. Give it `text`, `segments` or a full `transcript`; or an `error` to raise. Counts calls."""

    def __init__(
        self,
        *,
        text: str | None = None,
        segments: Sequence[Segment] | None = None,
        transcript: Transcript | None = None,
        error: BaseException | None = None,
        duration_s: float = 3.0,
        on_call: Callable[[Path], object] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        if transcript is None:
            if segments is None:
                segments = [Segment(0.0, duration_s, text, -0.2, 0.01, 1.2)] if text else []
            transcript = Transcript(segments=tuple(segments), duration_s=duration_s)
        self._transcript = transcript
        self._error = error
        self.on_call = on_call
        self.delay_s = delay_s
        self.calls = 0

    def status(self) -> VoiceStatus:
        return VoiceStatus(True, "ready")

    def transcribe(self, path: Path, *, max_seconds: float = MAX_SECONDS) -> Transcript:
        self.calls += 1
        if self.on_call is not None:
            self.on_call(path)
        if self.delay_s:
            time.sleep(self.delay_s)
        if self._error is not None:
            raise self._error
        if self._transcript.duration_s > max_seconds:
            raise AudioInvalid("too_long", 413, f"That recording is longer than {int(max_seconds)} seconds.")
        return self._transcript
