"""Logging with secret redaction. Secrets are masked in every message that passes through."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from typing import TextIO

MASK = "***"


def quiet_http_clients() -> None:
    """httpx logs every request URL at INFO, and a search URL holds the search words: keep request lines out of the logs."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            message = record.getMessage()
            for secret in self._secrets:
                message = message.replace(secret, MASK)
            record.msg = message
            record.args = None
        return True


def setup_logging(
    level: int = logging.INFO,
    *,
    stream: TextIO | None = None,
    secrets: Iterable[str] = (),
    marker: str = "_suitecore",
) -> logging.Handler:
    """Configure the root logger and return its handler.

    `marker` is the attribute set on the handler so a repeat call replaces only this app's earlier handler.
    Apps keep their historical marker (momentum: `_momentum`, vitalis: `_hlog`).
    """
    logger = logging.getLogger()
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter(secrets))
    for old in [h for h in logger.handlers if getattr(h, marker, False)]:
        logger.removeHandler(old)
    setattr(handler, marker, True)
    logger.addHandler(handler)
    logger.setLevel(level)
    quiet_http_clients()
    return handler
