"""Model setup: sha256 manifest check, refusal on mismatch, offline flags, status without loading the model."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from momentum import paths
from momentum.voice import model_setup
from momentum.voice.stt import FasterWhisperTranscriber
from momentum.voice.types import ModelMissing


def make_model(root: Path, files: dict[str, bytes]) -> dict[str, tuple[str, int]]:
    root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, tuple[str, int]] = {}
    for name, data in files.items():
        (root / name).write_bytes(data)
        manifest[name] = (hashlib.sha256(data).hexdigest(), len(data))
    return manifest


FILES = {"model.bin": b"weights" * 10, "config.json": b"{}", "tokenizer.json": b"{}", "vocabulary.txt": b"a\nb\n"}


def test_pinned_manifest_names_the_model_files_and_a_revision() -> None:
    assert set(model_setup.PINNED_FILES) == {"model.bin", "config.json", "tokenizer.json", "vocabulary.txt"}
    for digest, size in model_setup.PINNED_FILES.values():
        assert len(digest) == 64 and int(digest, 16) >= 0 and size > 0
    assert len(model_setup.PINNED_REVISION) == 40


def test_model_dir_is_under_the_xdg_data_dir() -> None:
    assert model_setup.model_dir() == paths.data_dir() / "models" / "base.en"


def test_verify_ok(tmp_path: Path) -> None:
    manifest = make_model(tmp_path / "m", FILES)
    assert model_setup.verify_dir(tmp_path / "m", manifest) == []


def test_verify_reports_missing_and_mismatch(tmp_path: Path) -> None:
    manifest = make_model(tmp_path / "m", FILES)
    (tmp_path / "m" / "model.bin").write_bytes(b"WEIGHTS" * 10)  # same size, different bytes
    (tmp_path / "m" / "config.json").write_bytes(b"{ }")  # different size
    (tmp_path / "m" / "vocabulary.txt").unlink()
    problems = model_setup.verify_dir(tmp_path / "m", manifest)
    assert any("model.bin" in p and "checksum" in p for p in problems)
    assert any("config.json" in p and "size" in p for p in problems)
    assert any("vocabulary.txt" in p and "missing" in p for p in problems)


def test_install_refuses_a_checksum_mismatch_and_leaves_no_partial_install(tmp_path: Path) -> None:
    src = tmp_path / "src"
    manifest = make_model(src, FILES)
    (src / "model.bin").write_bytes(b"EVILBIT" * 10)
    dest = tmp_path / "dest"
    with pytest.raises(model_setup.ModelSetupError):
        model_setup.install_from_directory(src, dest, manifest)
    assert not dest.exists()
    assert not list(tmp_path.glob("dest*"))


def test_install_copies_a_verified_model(tmp_path: Path) -> None:
    src = tmp_path / "src"
    manifest = make_model(src, FILES)
    (src / "extra-unlisted.txt").write_text("not copied")
    dest = tmp_path / "dest"
    model_setup.install_from_directory(src, dest, manifest)
    assert model_setup.verify_dir(dest, manifest) == []
    assert not (dest / "extra-unlisted.txt").exists()


def test_install_refuses_symlinked_source_files(tmp_path: Path) -> None:
    src = tmp_path / "src"
    manifest = make_model(src, FILES)
    real = tmp_path / "real.bin"
    real.write_bytes(FILES["model.bin"])
    (src / "model.bin").unlink()
    os.symlink(real, src / "model.bin")
    with pytest.raises(model_setup.ModelSetupError):
        model_setup.install_from_directory(src, tmp_path / "dest", manifest)


def test_offline_environment_is_set() -> None:
    env: dict[str, str] = {}
    model_setup.apply_offline_env(env)
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"


def test_status_missing_model_gives_the_setup_message() -> None:
    st = FasterWhisperTranscriber().status()
    assert not st.available
    assert "one-time setup" in st.message
    assert "model_setup" in st.message or "setup-voice" in st.message


def test_loading_without_the_model_raises_model_missing() -> None:
    with pytest.raises(ModelMissing) as err:
        FasterWhisperTranscriber()._load()
    assert "one-time setup" in err.value.public


def test_loading_a_model_with_a_bad_checksum_is_refused(tmp_path: Path) -> None:
    manifest = make_model(tmp_path / "m", FILES)
    (tmp_path / "m" / "config.json").write_bytes(b"{ }")
    engine = FasterWhisperTranscriber(model_path=tmp_path / "m", manifest=manifest)
    with pytest.raises(ModelMissing) as err:
        engine._load()
    assert "checksum" in err.value.public
