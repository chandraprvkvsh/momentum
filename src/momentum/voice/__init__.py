"""Local voice input: audio in, text out, entirely on this computer. See `service` for the pipeline rules."""

from __future__ import annotations

from momentum.voice.types import Transcriber, Transcript, VoiceError, VoiceStatus

__all__ = ["Transcriber", "Transcript", "VoiceError", "VoiceStatus", "doctor_check"]


def doctor_check(transcriber: Transcriber) -> dict[str, str]:
    """One Doctor row. The microphone itself can only be checked by the browser, so the row says so."""
    status = transcriber.status()
    if status.available:
        return {
            "label": "Voice input",
            "result": "ready",
            "detail": "speech model installed; the microphone is checked in your browser (localhost only)",
        }
    return {"label": "Voice input", "result": "needs setup", "detail": status.message}
