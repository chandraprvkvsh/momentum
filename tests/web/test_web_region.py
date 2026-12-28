"""The crisis copy follows `[profile] region` in config.toml, not a hard-coded country."""

from __future__ import annotations

from pathlib import Path

import pytest
from webhelpers import Site

from momentum import config

NOTE = "I want to end my life"


def test_region_from_config_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    assert config.load_region(path) == "US"
    path.write_text('[profile]\nregion = "IN"\n', encoding="utf-8")
    assert config.load_region(path) == "IN"
    path.write_text('[profile]\nregion = "Mars"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load_region(path)


def test_capture_uses_the_configured_region(site: Site) -> None:
    site.app.state.ctx.region = "IN"
    body = site.web.post("/capture", {"text": NOTE, "source": "text"}).text
    assert "14416" in body and "988" not in body
