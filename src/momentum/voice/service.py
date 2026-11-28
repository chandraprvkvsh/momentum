"""The upload pipeline: validate, write a private temp file, transcribe in a worker, always delete the file.

Rules this module enforces:
- the client never names the file: the temp name is a fresh uuid inside a 0700 per-user directory, mode 0600;
- the file is deleted in `finally`, by the worker thread that used it, even when the engine fails or times out;
- one recording at a time (a second caller gets `Busy`); a stuck worker keeps the slot until it really ends;
- nothing about the audio, the path or the transcript is logged, and engine exception text is never passed on.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from momentum import paths
from momentum.voice.audio import MAX_SECONDS, validate_upload
from momentum.voice.junk_filter import accept_segments
from momentum.voice.types import AudioInvalid, Busy, EngineError, Timeout, Transcriber, Transcript, VoiceError

__all__ = ["DEFAULT_TIMEOUT_S", "VoiceService", "default_transcriber", "service_for"]

log = logging.getLogger(__name__)
DEFAULT_TIMEOUT_S = 90.0
_default: Transcriber | None = None
_default_lock = threading.Lock()


def default_transcriber() -> Transcriber:
    """The real engine, created on first use. Importing faster-whisper and loading the model happen later still."""
    global _default
    with _default_lock:
        if _default is None:
            from momentum.voice.stt import FasterWhisperTranscriber

            _default = FasterWhisperTranscriber()
        return _default


def _private_run_dir(base: Callable[[], Path]) -> Path:
    directory = base()
    if directory.is_symlink():
        raise EngineError("The scratch folder for recordings is not safe to use.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise EngineError("The scratch folder for recordings is not safe to use.")
    if stat.S_IMODE(info.st_mode) != 0o700:
        directory.chmod(0o700)
    return directory


class VoiceService:
    def __init__(
        self,
        transcriber: Transcriber,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        run_dir: Callable[[], Path] = paths.runtime_dir,
    ) -> None:
        self.transcriber = transcriber
        self.timeout_s = timeout_s
        self._run_dir = run_dir
        self._slot = threading.Lock()

    def transcribe(self, data: bytes, content_type: str) -> Transcript:
        kind = validate_upload(data, content_type)
        directory = _private_run_dir(self._run_dir)
        if not self._slot.acquire(blocking=False):
            raise Busy
        done = threading.Event()
        box: dict[str, Any] = {}
        path = directory / f"{uuid.uuid4().hex}.{kind}"

        def work() -> None:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                box["result"] = self.transcriber.transcribe(path, max_seconds=MAX_SECONDS)
            except VoiceError as exc:
                box["error"] = exc
            except BaseException as exc:
                log.warning("voice engine raised %s", type(exc).__name__)
                box["error"] = EngineError("The speech engine stopped unexpectedly.")
            finally:
                path.unlink(missing_ok=True)
                self._slot.release()
                done.set()

        try:
            threading.Thread(target=work, name="voice-worker", daemon=True).start()
        except BaseException:
            self._slot.release()
            raise
        if not done.wait(self.timeout_s):
            raise Timeout
        error = box.get("error")
        if error is not None:
            raise error
        raw: Transcript = box["result"]
        if raw.duration_s > MAX_SECONDS:
            raise AudioInvalid("too_long", 413, f"That recording is longer than {MAX_SECONDS} seconds.")
        return Transcript(
            segments=tuple(accept_segments(raw.segments)), duration_s=raw.duration_s, language=raw.language
        )


def service_for(app: Any) -> VoiceService:
    """The app's voice service. Tests install `app.state.voice_transcriber`; otherwise the real engine is used."""
    state = app.state
    wanted: Transcriber = getattr(state, "voice_transcriber", None) or default_transcriber()
    service: VoiceService | None = getattr(state, "voice_service", None)
    if service is None or service.transcriber is not wanted:
        service = VoiceService(wanted)
        state.voice_service = service
    return service
