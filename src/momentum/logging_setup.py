"""Logging with secret redaction. The implementation moved to the shared core (`_core`) (momentum._core.logging_setup)."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TextIO

from momentum._core.logging_setup import MASK, RedactingFilter
from momentum._core.logging_setup import setup_logging as _setup_logging

__all__ = ["MASK", "RedactingFilter", "setup_logging"]

_MARKER = "_momentum"


def setup_logging(
    level: int = logging.INFO,
    *,
    stream: TextIO | None = None,
    secrets: Iterable[str] = (),
) -> logging.Handler:
    """Configure the root logger and return its handler (handler marker kept from before the move)."""
    return _setup_logging(level, stream=stream, secrets=secrets, marker=_MARKER)
