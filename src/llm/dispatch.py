"""Bind a fresh authorization check to one synchronous model call and its retries.

The check and transmission are not atomic. A withdrawal after the final check can race
the send, including retries internal to a third-party SDK. Nothing already sent is recalled.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

from src.llm.base import LLMClient, LLMConfigurationError, LLMResponse

_CHECK: ContextVar[Callable[[], None] | None] = ContextVar("dispatch_check", default=None)


def check_dispatch() -> None:
    """Repeat the bound check before each application-controlled transmission."""
    check = _CHECK.get()
    if check is not None:
        try:
            check()
        except Exception:
            # Configuration failures stop fallback. Never expose repository error text.
            raise LLMConfigurationError("Model dispatch is not authorized.") from None


class AuthorizedClient:
    """Request-scoped wrapper. Never mutate a shared provider or serialize authority."""

    def __init__(self, client: LLMClient, check: Callable[[], None]) -> None:
        self._client = client
        self._check = check
        self.provider = getattr(client, "provider", "unknown")
        self.model = getattr(client, "model", "unknown")
        self.configured = bool(getattr(client, "configured", False))

    def _call[T](self, invoke: Callable[[], T]) -> T:
        token = _CHECK.set(self._check)
        try:
            check_dispatch()
            return invoke()
        finally:
            _CHECK.reset(token)

    def generate(self, prompt: str) -> LLMResponse:
        return self._call(lambda: self._client.generate(prompt))

    @property
    def generate_structured(self) -> Callable[..., Any]:
        structured = getattr(self._client, "generate_structured", None)
        if not callable(structured):
            raise AttributeError("generate_structured")
        return lambda prompt, schema_model: self._call(lambda: structured(prompt, schema_model))
