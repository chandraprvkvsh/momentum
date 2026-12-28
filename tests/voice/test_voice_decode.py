"""PyAV decoding to mono 16 kHz float32 (needs the `voice` extra's av and numpy; skipped without them)."""

from __future__ import annotations

from pathlib import Path

import pytest
from voicehelpers import FIXTURES, wav_bytes

pytest.importorskip("av")
np = pytest.importorskip("numpy")

from momentum.voice.stt import SAMPLE_RATE, decode_audio  # noqa: E402
from momentum.voice.types import AudioInvalid  # noqa: E402


def test_wav_decodes_to_float32_mono_16k(tmp_path: Path) -> None:
    f = tmp_path / "a.wav"
    f.write_bytes(wav_bytes(2.0, rate=8000))
    audio = decode_audio(f, 120)
    assert audio.dtype == np.float32 and audio.ndim == 1
    assert abs(len(audio) / SAMPLE_RATE - 2.0) < 0.1
    assert float(np.abs(audio).max()) <= 1.0


def test_fixture_speech_wav_and_webm_decode() -> None:
    for name in ("speech_vet.wav", "speech_vet.webm"):
        path = FIXTURES / name
        if path.exists():
            assert len(decode_audio(path, 120)) > SAMPLE_RATE


def test_garbage_is_refused_without_leaking_the_decoder_message(tmp_path: Path) -> None:
    f = tmp_path / "x.wav"
    f.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40)
    with pytest.raises(AudioInvalid) as err:
        decode_audio(f, 120)
    assert err.value.code == "wrong_type"
    assert str(tmp_path) not in err.value.public


def test_audio_over_the_limit_is_refused_early(tmp_path: Path) -> None:
    f = tmp_path / "long.wav"
    f.write_bytes(wav_bytes(10.0, rate=8000))
    with pytest.raises(AudioInvalid) as err:
        decode_audio(f, 2)
    assert err.value.code == "too_long" and err.value.status == 413
