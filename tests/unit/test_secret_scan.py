import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "secret_scan.py"


def scan(root: Path) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), "--root", str(root)]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_clean_tree_passes(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("print('hello')\ncontact = 'someone@example.com'\nphone = '555-010-1234'\n")
    result = scan(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_planted_keys_are_detected_without_echo(tmp_path: Path) -> None:
    fake_values = {
        "openai.txt": "key = " + "sk-" + "A1b2C3d4" * 4,
        "github.txt": "tok " + "ghp_" + "Z9y8X7w6" * 5,
        "aws.txt": "id " + "AKIA" + "ABCDEFGHIJKLMNOP",
        "slack.txt": "t " + "xox" + "b-1234567890-abcdefghij",
        "pem.txt": "-----" + "BEGIN RSA PRIVATE KEY-----",
    }
    for name, content in fake_values.items():
        (tmp_path / name).write_text("line one\n" + content + "\n")
    result = scan(tmp_path)
    assert result.returncode == 1
    out = result.stdout + result.stderr
    for name in fake_values:
        assert f"{name}:2" in out
    for content in fake_values.values():
        for token in content.split():
            if len(token) > 12:
                assert token not in out


def test_real_looking_email_and_phone_are_flagged(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("write to jane.roe@gmail.com\n")  # secret-scan: allow
    (tmp_path / "b.md").write_text("call +1 415 867 5309 today\n")  # secret-scan: allow
    (tmp_path / "c.md").write_text("call 415-867-5309 today\n")  # secret-scan: allow
    result = scan(tmp_path)
    assert result.returncode == 1
    out = result.stdout
    assert "a.md:1" in out and "b.md:1" in out and "c.md:1" in out
    assert "gmail" not in out and "867" not in out


def test_skips_venv_and_binary_files(tmp_path: Path) -> None:
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "x.py").write_text("k = '" + "sk-" + "Q" * 40 + "'\n")
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01" + b"sk-" + b"Q" * 40)
    assert scan(tmp_path).returncode == 0


def test_allow_marker_skips_a_line(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("call 415-867-5309 today  # secret-scan: allow\n")  # secret-scan: allow
    assert scan(tmp_path).returncode == 0
