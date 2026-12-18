"""Scripted, bounded tool-gateway fakes (INV-3 S5). Test-only.

Importable without pytest, so the container smoke (#159) can run in the API image.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from packages.investigation.gateway import (
    ConsentSnapshot,
    ProviderAttemptBound,
    ProviderEnvelope,
)
from packages.investigation.state import InvestigationScope
from src.documents.index_types import RetrievedChunk
from src.documents.retriever import RetrievalResult
from src.llm.base import LLMResponse
from src.llm.bounded import BoundedModelAdapter
from src.llm.observability import report_fallbacks, report_served_by, report_usage
from tests.investigation_fixtures import investigation_authority

CANARY = "CANARY-confidential-passage-7731"
FILENAME = f"board-minutes-{CANARY}.pdf"
MAX_INPUT = 4_000
CAP = 1_000
NOW = datetime(2026, 10, 17, 12, tzinfo=UTC)


def _chunk(
    text: str = "Prices rose by 5% on 1 July.", *, score: float = 0.81, **metadata: Any
) -> RetrievedChunk:
    meta = {"filename": FILENAME, "page_number": 3, "chunk_index": 7} | metadata
    return RetrievedChunk(text=text, metadata=meta, distance=0.2, relevance_score=score)


class SpyRetriever:
    def __init__(self, chunks: list[RetrievedChunk] | None = None) -> None:
        self.chunks = [_chunk()] if chunks is None else chunks
        self.calls: list[tuple[str, int]] = []

    def retrieve(self, question: str, top_k: int = 4) -> RetrievalResult:
        self.calls.append((question, top_k))
        return RetrievalResult(question=question, chunks=list(self.chunks), candidates_considered=9)


class SpyResolver:
    def __init__(self, retriever: Any = None, error: Exception | None = None) -> None:
        self.retriever = retriever
        self.error = error
        self.calls: list[tuple[InvestigationScope, int]] = []

    def resolve(self, scope: InvestigationScope, epoch: int) -> Any:
        self.calls.append((scope, epoch))
        if self.error is not None:
            raise self.error
        return self.retriever


EXACT_BOUND = ProviderAttemptBound(
    provider="offline-exact",
    model="exact-1",
    data_recipient="Exact Provider",
    max_attempts=1,
    max_output_tokens=CAP,
    input_bounded=True,
)
EXACT_ENVELOPE = ProviderEnvelope(members=(EXACT_BOUND,))
SYSTEM_TEXT = "Follow the application task exactly."


@dataclass(eq=False)
class ExactAdapter(BoundedModelAdapter):
    """A provider whose limits hold by construction, plus switches that break each guarantee.

    Honest by default: it bills one input token per UTF-8 byte of the complete request it sends
    (its system text plus the prompt) and counts exactly that before the call; it bills at most
    the output cap it is sent; it makes one request and reports it with ``report_usage`` and
    ``report_served_by``. Every other field is an adversarial deviation from that contract.
    """

    text: str = "Prices rose by 5% last quarter. Source 1"
    output_tokens: int = 120
    error: Exception | None = None
    during: Callable[[], None] | None = None
    undercount: int = 0  # count fewer input tokens than the provider bills
    extra_input: int = 0  # bill input the count never saw
    ignore_cap: bool = False  # bill all output tokens whatever the cap
    hidden_retries: int = 0  # extra billed requests inside one generate_once
    reported_retries: int = 0
    fallbacks: int = 0
    usage: str = "complete"  # "none", "no_prompt", or "no_output"
    served_by: tuple[str, str] | None = None
    answered_as: tuple[str, str] | None = None
    prompts: list[str] = field(default_factory=list)
    caps: list[int] = field(default_factory=list)

    @property
    def bound(self) -> ProviderAttemptBound:
        return EXACT_BOUND

    def billed_input(self, prompt: str) -> int:
        return len((SYSTEM_TEXT + prompt).encode("utf-8")) + self.extra_input

    def count_input_tokens(self, prompt: str) -> int:
        return len((SYSTEM_TEXT + prompt).encode("utf-8")) - self.undercount

    def billed_output(self, cap: int) -> int:
        return self.output_tokens if self.ignore_cap else min(self.output_tokens, cap)

    def generate_once(self, prompt: str, *, max_output_tokens: int) -> LLMResponse:
        self.prompts.append(prompt)
        self.caps.append(max_output_tokens)
        if self.during is not None:
            self.during()
        if self.error is not None:
            raise self.error
        prompt_tokens: int | None = self.billed_input(prompt)
        output_tokens: int | None = self.billed_output(max_output_tokens)
        if self.usage == "no_prompt":
            prompt_tokens = None
        if self.usage == "no_output":
            output_tokens = None
        for _ in range(1 + self.hidden_retries):
            if self.usage != "none":
                report_usage(
                    prompt_tokens=prompt_tokens,
                    output_tokens=output_tokens,
                    retries=self.reported_retries,
                )
        if self.fallbacks:
            report_fallbacks(self.fallbacks)
        report_served_by(*(self.served_by or (EXACT_BOUND.provider, EXACT_BOUND.model)))
        provider, model = self.answered_as or (EXACT_BOUND.provider, EXACT_BOUND.model)
        return LLMResponse(text=self.text, model=model, provider=provider)


class Clock:
    def __init__(self) -> None:
        self.now_value = NOW

    def now(self) -> datetime:
        return self.now_value


class Cancellation:
    def __init__(self) -> None:
        self.cancel_requested = False


def exact_authority(**overrides: Any) -> Any:
    """The fixture authority, with the exact adapter as the envelope's only member."""
    fields: dict[str, Any] = {
        "provider_envelope": EXACT_ENVELOPE,
        "required_recipients": ("Exact Provider",),
        "consent": ConsentSnapshot(
            accepted_at=NOW - timedelta(hours=4),
            notice_version="v1",
            recipients=("Exact Provider",),
        ),
    }
    return investigation_authority(**(fields | overrides))
