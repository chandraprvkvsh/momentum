"""`momentum transcribe <file>`: local only, prints the transcript, clear exit codes."""

from __future__ import annotations

from pathlib import Path

import pytest
from voicehelpers import wav_bytes

from momentum import cli
from momentum.voice import service as service_mod
from momentum.voice.stt import FakeTranscriber


def test_transcribe_prints_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "a.wav"
    f.write_bytes(wav_bytes(0.5))
    monkeypatch.setattr(service_mod, "default_transcriber", lambda: FakeTranscriber(text="Ring the vet tomorrow."))
    assert cli.main(["transcribe", str(f)]) == 0
    assert capsys.readouterr().out.strip() == "Ring the vet tomorrow."
    assert f.exists(), "the user's file is never touched"


def test_missing_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["transcribe", str(tmp_path / "nope.wav")]) == 2
    assert "no such file" in capsys.readouterr().err.lower()


def test_not_audio_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "x.wav"
    f.write_text("#!/bin/sh\n")
    assert cli.main(["transcribe", str(f)]) == 2
    assert capsys.readouterr().out == ""


def test_model_missing_exits_3_with_setup_hint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = tmp_path / "a.wav"
    f.write_bytes(wav_bytes(0.5))
    assert cli.main(["transcribe", str(f)]) == 3
    assert "one-time setup" in capsys.readouterr().err


def test_engine_failure_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "a.wav"
    f.write_bytes(wav_bytes(0.5))
    monkeypatch.setattr(service_mod, "default_transcriber", lambda: FakeTranscriber(error=RuntimeError("x")))
    assert cli.main(["transcribe", str(f)]) == 1


def test_empty_transcript_says_so_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "a.wav"
    f.write_bytes(wav_bytes(0.5))
    monkeypatch.setattr(service_mod, "default_transcriber", lambda: FakeTranscriber(text=""))
    assert cli.main(["transcribe", str(f)]) == 0
    cap = capsys.readouterr()
    assert cap.out == "" and "didn't catch" in cap.err.lower()
