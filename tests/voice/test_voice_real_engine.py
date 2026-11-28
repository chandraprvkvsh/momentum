"""Real-engine smoke test (marker `voice`, excluded by default): runs only if the pinned model is installed.

Run alone with: scripts/test.sh -m voice tests/voice/test_voice_real_engine.py
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from voicehelpers import FIXTURES

from momentum.voice import model_setup
from momentum.voice.service import VoiceService
from momentum.voice.stt import FasterWhisperTranscriber

pytestmark = pytest.mark.voice


def real_model_dir() -> Path:
    """The real model location: the autouse fixture redirects XDG, so rebuild it from HOME."""
    base = Path(os.environ.get("MOMENTUM_REAL_DATA_HOME") or Path(os.path.expanduser("~")) / ".local" / "share")
    return base / "momentum" / "models" / "base.en"


@pytest.fixture
def engine() -> FasterWhisperTranscriber:
    d = real_model_dir()
    if model_setup.verify_dir(d, model_setup.PINNED_FILES, quick=True):
        pytest.skip("the pinned speech model is not installed; run: python -m momentum.voice.model_setup")
    pytest.importorskip("faster_whisper")
    return FasterWhisperTranscriber(model_path=d)


def test_generated_tone_transcribes_without_crashing(engine: FasterWhisperTranscriber) -> None:
    data = (FIXTURES / "tone_3s.wav").read_bytes()
    out = VoiceService(engine).transcribe(data, "audio/wav")
    assert isinstance(out.text, str)  # a tone has no words: nothing else is asserted


def test_generated_speech_wav_gives_non_empty_text(engine: FasterWhisperTranscriber) -> None:
    data = (FIXTURES / "speech_vet.wav").read_bytes()
    out = VoiceService(engine).transcribe(data, "audio/wav")
    assert out.text.strip()


def test_webm_container_decodes_through_pyav(engine: FasterWhisperTranscriber) -> None:
    webm = FIXTURES / "speech_vet.webm"
    if not webm.exists():
        pytest.skip("no webm fixture (PyAV could not encode one)")
    out = VoiceService(engine).transcribe(webm.read_bytes(), "audio/webm;codecs=opus")
    assert out.text.strip()
