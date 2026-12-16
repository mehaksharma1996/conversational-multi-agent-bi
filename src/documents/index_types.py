"""Backend-neutral document-index types shared by every ``DocumentIndex`` implementation.

These used to live in ``src.documents.vector_store`` (the Chroma module). They are here so the
Chroma module can be deleted in SEC-2 S5 without touching callers; ``vector_store`` re-exports
them until then (ADR 0027).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

DEFAULT_EMBEDDING_BATCH_SIZE: Final = 64

#: Closed set of failure categories (contract section 6). Each means "no document evidence".
INDEX_FAILURE_CATEGORIES: Final = frozenset(
    {
        "index_unreadable",
        "index_scope_mismatch",
        "index_model_mismatch",
        "index_format_unsupported",
        "index_key_mismatch",
        "index_key_required",
        "index_retired",
        "index_resource_exhausted",
        "legacy_index_requires_reupload",
    }
)


#: The one user-facing sentence for a legacy (Chroma-built) index, owner-approved 2026-12-12
#: (contract section 11). Every surface shows exactly this text.
LEGACY_INDEX_MESSAGE: Final = (
    "These documents were indexed by a retired search backend. "
    "Upload the PDFs again to search them."
)


@dataclass(frozen=True)
class RetrievedChunk:
    text: str
    metadata: dict
    distance: float | None
    relevance_score: float | None = None


class DocumentIndexError(RuntimeError):
    """A document index refused to answer; ``category`` is one of ``INDEX_FAILURE_CATEGORIES``.

    The message is a fixed, content-free sentence. It never carries a path, key, scope, filename,
    chunk text or SQL, so it is safe to log and to map to a refusal.
    """

    def __init__(self, category: str, message: str | None = None) -> None:
        if category not in INDEX_FAILURE_CATEGORIES:
            raise ValueError("Unknown document index failure category.")
        self.category = category
        super().__init__(message or f"Document index unavailable ({category}).")


class IndexGenerationChanged(RuntimeError):
    """The index committed a new generation after the caller read ``expected_generation``."""

    def __init__(self) -> None:
        super().__init__("The document index changed during retrieval.")


def page_span(metadata: dict) -> tuple[int, int] | None:
    """Inclusive page span; ``page_number`` is an int or a span string such as ``"8-10"``."""
    value = metadata.get("page_number")
    if isinstance(value, int) and not isinstance(value, bool):
        return value, value
    if isinstance(value, str):
        first, _, last = value.partition("-")
        if first.strip().isdigit() and (not last or last.strip().isdigit()):
            return int(first), int(last or first)
    return None


def metadata_matches(
    metadata: dict,
    filename: str | None,
    page_min: int | None,
    page_max: int | None,
) -> bool:
    """Whether a chunk is in ``filename`` and its page span overlaps ``[page_min, page_max]``."""
    if filename is not None and metadata.get("filename") != filename:
        return False
    if page_min is None and page_max is None:
        return True
    span = page_span(metadata)
    if span is None:
        return False
    first, last = span
    return (page_min is None or last >= page_min) and (page_max is None or first <= page_max)
