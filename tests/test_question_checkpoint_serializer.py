"""The question graph's checkpoint allowlist must name each class where it is defined.

The serializer records ``type.__module__``, so an entry that names a re-export never matches:
LangGraph then blocks the object and restores it as a plain ``dict``. That happened to
``RetrievedChunk`` when it moved to ``src.documents.index_types`` (SEC-2 S1): a hybrid answer
resumed after SQL approval came back with dict chunks.
"""

from __future__ import annotations

import importlib
import logging

import pytest

from src.agents.rag_agent import RAGAnswer
from src.documents.index_types import RetrievedChunk
from src.orchestration.graph_state import AnswerDiagnostics
from src.orchestration.langgraph_orchestrator import _format_sources, build_checkpoint_serializer


def _allowlist() -> tuple[tuple[str, str], ...]:
    entries = build_checkpoint_serializer()._allowed_msgpack_modules
    assert entries and entries is not True
    return tuple(sorted(tuple(entry) for entry in entries))


@pytest.mark.parametrize("module_name, class_name", _allowlist())
def test_every_allowlisted_class_is_named_by_its_defining_module(
    module_name: str, class_name: str
) -> None:
    cls = getattr(importlib.import_module(module_name), class_name)
    assert (cls.__module__, cls.__qualname__) == (module_name, class_name)


def test_a_hybrid_document_result_round_trips_with_its_types(
    caplog: pytest.LogCaptureFixture,
) -> None:
    chunk = RetrievedChunk(
        text="Refunds over 500 need approval.",
        metadata={"filename": "policy.pdf", "page": 2, "chunk_index": 0},
        distance=0.12,
    )
    state = {
        "document_result": RAGAnswer(question="q", answer="a", retrieved_chunks=[chunk]),
        "diagnostics": AnswerDiagnostics(),
    }
    serializer = build_checkpoint_serializer()

    with caplog.at_level(logging.WARNING, logger="langgraph.checkpoint.serde.jsonplus"):
        restored = serializer.loads_typed(serializer.dumps_typed(state))

    # Whole-state equality is not asserted: msgpack restores tuples as lists, a separate effect.
    assert type(restored["document_result"]) is RAGAnswer
    assert restored["document_result"].retrieved_chunks == [chunk]
    assert type(restored["document_result"].retrieved_chunks[0]) is RetrievedChunk
    assert _format_sources(restored["document_result"].retrieved_chunks) == _format_sources([chunk])
    assert not [r for r in caplog.records if "Blocked deserialization" in r.getMessage()]
