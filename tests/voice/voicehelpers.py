"""Helpers for the voice tests: synthetic audio bytes, a transcript builder, and the permissions of a temp dir."""

from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path

from momentum.voice.types import Segment, Transcript

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "audio"


def wav_bytes(seconds: float = 1.0, rate: int = 16000, freq: float = 440.0) -> bytes:
    """A mono 16-bit sine tone. Synthetic: no person is ever recorded."""
    frames = int(seconds * rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(
            b"".join(struct.pack("<h", int(3000 * math.sin(2 * math.pi * freq * i / rate))) for i in range(frames))
        )
    return buf.getvalue()


def webm_stub(size: int = 2048) -> bytes:
    """Bytes with the EBML magic of WebM. The fake engine never decodes it."""
    return b"\x1a\x45\xdf\xa3" + b"\x00" * (size - 4)


def ogg_stub(size: int = 2048) -> bytes:
    return b"OggS" + b"\x00" * (size - 4)


def mp4_stub(size: int = 2048) -> bytes:
    return b"\x00\x00\x00\x20ftypM4A " + b"\x00" * (size - 12)


def seg(text: str, start: float = 0.0, end: float = 2.0, logprob: float = -0.3, no_speech: float = 0.01) -> Segment:
    return Segment(
        start=start, end=end, text=text, avg_logprob=logprob, no_speech_prob=no_speech, compression_ratio=1.2
    )


def transcript(text: str, **kw: float) -> Transcript:
    return Transcript(segments=(seg(text, **kw),), duration_s=3.0)
