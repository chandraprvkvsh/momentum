"""Upload validation: size, type, magic bytes, emptiness, duration. Nothing is decoded before these pass."""

from __future__ import annotations

import pytest
from voicehelpers import mp4_stub, ogg_stub, wav_bytes, webm_stub

from momentum.voice.audio import MAX_BYTES, MAX_SECONDS, detect_kind, validate_upload
from momentum.voice.types import AudioInvalid


def test_limits_match_the_plan() -> None:
    assert MAX_BYTES == 5 * 1024 * 1024
    assert MAX_SECONDS == 120


@pytest.mark.parametrize(
    ("data", "kind"),
    [(wav_bytes(0.1), "wav"), (webm_stub(), "webm"), (ogg_stub(), "ogg"), (mp4_stub(), "mp4")],
)
def test_detect_kind_by_magic(data: bytes, kind: str) -> None:
    assert detect_kind(data) == kind


@pytest.mark.parametrize(
    "data", [b"", b"MZ\x90\x00", b"#!/bin/sh\nrm -rf ~\n", b"RIFF\x00\x00\x00\x00AVI LIST", b"\x7fELF"]
)
def test_detect_kind_rejects_other_content(data: bytes) -> None:
    assert detect_kind(data) is None


@pytest.mark.parametrize(
    ("data", "ctype"),
    [
        (wav_bytes(0.2), "audio/wav"),
        (wav_bytes(0.2), "audio/x-wav"),
        (wav_bytes(0.2), "audio/wave"),
        (webm_stub(), "audio/webm"),
        (webm_stub(), "audio/webm;codecs=opus"),
        (webm_stub(), "Audio/WebM; codecs=opus"),
        (ogg_stub(), "audio/ogg; codecs=opus"),
        (mp4_stub(), "audio/mp4"),
    ],
)
def test_good_uploads_pass(data: bytes, ctype: str) -> None:
    assert validate_upload(data, ctype) in ("wav", "webm", "ogg", "mp4")


def test_empty_is_refused() -> None:
    with pytest.raises(AudioInvalid) as err:
        validate_upload(b"", "audio/webm")
    assert err.value.code == "empty" and err.value.status == 400


def test_oversize_is_refused_before_anything_else() -> None:
    with pytest.raises(AudioInvalid) as err:
        validate_upload(b"\x1a\x45\xdf\xa3" + b"\x00" * MAX_BYTES, "audio/webm")
    assert err.value.code == "too_large" and err.value.status == 413


def test_exactly_the_limit_is_allowed() -> None:
    data = b"\x1a\x45\xdf\xa3" + b"\x00" * (MAX_BYTES - 4)
    assert validate_upload(data, "audio/webm") == "webm"


@pytest.mark.parametrize(
    "ctype",
    [
        "",
        "text/html",
        "application/octet-stream",
        "video/webm",
        "audio/webm/../x",
        "audio/webm, text/html",
        "audio/*",
        "image/png",
        "audio/mpeg",
    ],
)
def test_wrong_or_tricky_content_types_are_refused(ctype: str) -> None:
    with pytest.raises(AudioInvalid) as err:
        validate_upload(webm_stub(), ctype)
    assert err.value.code == "wrong_type" and err.value.status == 415


def test_content_type_must_agree_with_the_bytes() -> None:
    with pytest.raises(AudioInvalid) as err:
        validate_upload(b"#!/bin/sh\necho hi\n" + b"\x00" * 100, "audio/webm")
    assert err.value.code == "wrong_type"
    with pytest.raises(AudioInvalid):
        validate_upload(wav_bytes(0.2), "audio/webm")
    with pytest.raises(AudioInvalid):
        validate_upload(webm_stub(), "audio/wav")


def test_wav_longer_than_120_seconds_is_refused_from_its_header() -> None:
    data = wav_bytes(121, rate=8000)
    assert len(data) < MAX_BYTES
    with pytest.raises(AudioInvalid) as err:
        validate_upload(data, "audio/wav")
    assert err.value.code == "too_long" and err.value.status == 413


def test_wav_of_exactly_120_seconds_is_allowed() -> None:
    assert validate_upload(wav_bytes(120, rate=8000), "audio/wav") == "wav"


def test_corrupt_wav_header_is_refused() -> None:
    with pytest.raises(AudioInvalid):
        validate_upload(b"RIFF\x10\x00\x00\x00WAVEjunkjunkjunk", "audio/wav")
