"""Runs voice_refusal.test.mjs: what voice.js says when `/voice` answers with a page instead of JSON."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_voice_js_explains_refusals_that_are_not_json() -> None:
    script = Path(__file__).with_name("voice_refusal.test.mjs")
    done = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
