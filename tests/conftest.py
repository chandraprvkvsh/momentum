"""Shared test setup: socket guard, isolated environment, fake LLM fixtures."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from typing import Any

import pytest

from fake_llm.server import FakeLLMController, start_fake_llm


def _is_loopback_host(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode()
    if not isinstance(host, str):
        return False
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _check_address(sock: socket.socket, address: Any) -> None:
    if sock.family == socket.AF_UNIX:
        return
    if isinstance(address, tuple) and address and _is_loopback_host(address[0]):
        return
    raise RuntimeError(f"socket guard: non-loopback connection blocked ({address!r}); mark the test 'live' to allow it")


@pytest.fixture(autouse=True)
def socket_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail any non-loopback connection unless the test is marked `live`."""
    if request.node.get_closest_marker("live") is not None:
        yield
        return

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> None:
        _check_address(self, address)
        real_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _check_address(self, address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    yield


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the real home directory and any real LLM settings."""
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "FAKE_LLM_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg-run"))


@pytest.fixture
def fake_llm_ctl() -> Iterator[FakeLLMController]:
    """A running fake LLM server on an ephemeral 127.0.0.1 port, with a control handle."""
    server = start_fake_llm()
    try:
        yield server.controller
    finally:
        server.stop()


@pytest.fixture
def fake_llm(fake_llm_ctl: FakeLLMController) -> str:
    """Base URL (no /v1 suffix) of a running fake LLM server."""
    return fake_llm_ctl.base_url
