"""A stand-in LLM for when no endpoint is configured: every call reports an HTTP error, so services fall back."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from momentum.interfaces import ChatMessage, LLMResult, Usage


class OfflineLLM:
    def complete_json(
        self,
        task: str,
        messages: Sequence[ChatMessage],
        schema: dict[str, Any],
        max_tokens: int,
        reasoning: str,
    ) -> LLMResult:
        return LLMResult(data=None, raw="", usage=Usage(), outcome="http_error")
