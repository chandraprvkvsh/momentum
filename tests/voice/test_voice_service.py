"""The service owns the temp file: 0600, uuid name inside the runtime dir, deleted in `finally`, one at a time."""

from __future__ import annotations

import logging
import os
import stat
import threading
import time
from pathlib import Path

import pytest
from voicehelpers import seg, wav_bytes, webm_stub

from momentum import paths
from momentum.voice.service import VoiceService
from momentum.voice.stt import FakeTranscriber
from momentum.voice.types import AudioInvalid, Busy, EngineError, Timeout, Transcript


def run_dir() -> Path:
    return paths.runtime_dir()


def leftovers() -> list[str]:
    d = run_dir()
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def test_happy_path_returns_filtered_transcript_and_leaves_nothing() -> None:
    fake = FakeTranscriber(segments=[seg("Ring the vet tomorrow."), seg("Thanks for watching!", start=3, end=4)])
    out = VoiceService(fake).transcribe(wav_bytes(0.3), "audio/wav")
    assert out.text == "Ring the vet tomorrow."
    assert leftovers() == []


def test_temp_file_is_0600_uuid_named_in_runtime_dir_and_dir_is_private() -> None:
    seen: dict[str, object] = {}

    def spy(path: Path) -> None:
        seen["path"] = path
        seen["mode"] = stat.S_IMODE(path.stat().st_mode)
        seen["dir_mode"] = stat.S_IMODE(path.parent.stat().st_mode)
        seen["size"] = path.stat().st_size

    VoiceService(FakeTranscriber(text="hello", on_call=spy)).transcribe(wav_bytes(0.3), "audio/wav")
    path = seen["path"]
    assert isinstance(path, Path)
    assert path.parent == run_dir()
    assert seen["mode"] == 0o600
    assert seen["dir_mode"] == 0o700
    assert len(path.stem) == 32 and int(path.stem, 16) >= 0
    assert not path.exists()


def test_temp_file_deleted_when_the_engine_raises() -> None:
    with pytest.raises(EngineError):
        VoiceService(FakeTranscriber(error=RuntimeError("boom with secret words"))).transcribe(
            wav_bytes(0.3), "audio/wav"
        )
    assert leftovers() == []


def test_temp_file_deleted_when_validation_fails_and_none_is_written() -> None:
    with pytest.raises(AudioInvalid):
        VoiceService(FakeTranscriber(text="x")).transcribe(b"MZ" + b"\x00" * 50, "audio/wav")
    assert leftovers() == []


def test_engine_error_message_does_not_carry_the_exception_text() -> None:
    with pytest.raises(EngineError) as err:
        VoiceService(FakeTranscriber(error=RuntimeError("my private transcript text"))).transcribe(
            wav_bytes(0.3), "audio/wav"
        )
    assert "private" not in err.value.public
    assert "private" not in str(err.value)


def test_decoded_duration_over_the_limit_is_refused_and_cleaned_up() -> None:
    fake = FakeTranscriber(text="long", duration_s=500.0)
    with pytest.raises(AudioInvalid) as err:
        VoiceService(fake).transcribe(webm_stub(), "audio/webm")
    assert err.value.code == "too_long"
    assert leftovers() == []


def test_transcript_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    VoiceService(FakeTranscriber(text="my secret dictated sentence")).transcribe(wav_bytes(0.3), "audio/wav")
    with pytest.raises(EngineError):
        VoiceService(FakeTranscriber(error=RuntimeError("my secret dictated sentence"))).transcribe(
            wav_bytes(0.3), "audio/wav"
        )
    assert "secret dictated" not in caplog.text
    assert str(run_dir()) not in caplog.text


def test_one_at_a_time_second_caller_gets_busy() -> None:
    gate = threading.Event()
    started = threading.Event()

    def slow(_path: Path) -> None:
        started.set()
        gate.wait(5)

    svc = VoiceService(FakeTranscriber(text="one", on_call=slow))
    results: list[Transcript] = []
    t = threading.Thread(target=lambda: results.append(svc.transcribe(wav_bytes(0.3), "audio/wav")))
    t.start()
    assert started.wait(5)
    with pytest.raises(Busy):
        svc.transcribe(wav_bytes(0.3), "audio/wav")
    gate.set()
    t.join(5)
    assert results and results[0].text == "one"
    assert svc.transcribe(wav_bytes(0.3), "audio/wav").text == "one"


def test_timeout_returns_an_error_but_the_file_is_still_deleted_when_the_worker_ends() -> None:
    gate = threading.Event()
    svc = VoiceService(FakeTranscriber(text="late", on_call=lambda _p: gate.wait(5)), timeout_s=0.2)
    with pytest.raises(Timeout):
        svc.transcribe(wav_bytes(0.3), "audio/wav")
    with pytest.raises(Busy):  # the worker is still running, so still one at a time
        svc.transcribe(wav_bytes(0.3), "audio/wav")
    gate.set()
    deadline = time.time() + 5
    while leftovers() and time.time() < deadline:
        time.sleep(0.05)
    assert leftovers() == []
    assert svc.transcribe(wav_bytes(0.3), "audio/wav").text == "late"


def test_uuid_names_never_repeat_and_user_names_are_not_a_parameter() -> None:
    names: list[str] = []
    svc = VoiceService(FakeTranscriber(text="a", on_call=lambda p: names.append(p.name)))
    for _ in range(3):
        svc.transcribe(wav_bytes(0.2), "audio/wav")
    assert len(set(names)) == 3
    import inspect

    assert "filename" not in inspect.signature(svc.transcribe).parameters


def test_runtime_dir_symlink_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    d = run_dir()
    d.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, d)
    with pytest.raises(EngineError):
        VoiceService(FakeTranscriber(text="x")).transcribe(wav_bytes(0.2), "audio/wav")
    assert list(target.iterdir()) == []
