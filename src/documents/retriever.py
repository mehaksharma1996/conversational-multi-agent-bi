"""Document retriever convenience wrapper."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Protocol

from src.documents.index_types import IndexGenerationChanged, RetrievedChunk, metadata_matches
from src.documents.reranker import Reranker

if TYPE_CHECKING:
    from src.documents.index_selection import DocumentIndexStore

LOGGER = logging.getLogger(__name__)
_DUPLICATE_OVERLAP_THRESHOLD = 0.7
# Contract section 5.1, item 9: one retry, then no evidence, never a mixed-generation result.
GENERATION_ATTEMPTS = 2


@dataclass(frozen=True)
class RetrievalResult:
    question: str
    chunks: list[RetrievedChunk]
    candidates_considered: int = 0
    candidates_rejected_by_distance: int = 0
    duplicates_skipped: int = field(default=0)
    lexical_candidates: int = 0
    lexical_only_accepted: int = 0
    reranked: int = 0
    rerank_failed: int = 0
    # Generation-checked stores only: retries spent, and whether evidence was withheld because
    # the index kept changing during retrieval.
    generation_retries: int = 0
    generation_conflict: bool = False
    # Request-local provenance for the API dispatch check. Never export to telemetry.
    generation: int | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class RetrievalFilter:
    """Internal metadata filter: restrict retrieval to one file and/or a page range."""

    filename: str | None = None
    page_min: int | None = None
    page_max: int | None = None

    @property
    def has_page_range(self) -> bool:
        return self.page_min is not None or self.page_max is not None

    def index_where(self) -> dict | None:
        """Only the filename is pushed down: page numbers are spans like ``"8-10"``, not ints."""
        return {"filename": self.filename} if self.filename is not None else None

    def matches(self, metadata: dict) -> bool:
        return metadata_matches(metadata, self.filename, self.page_min, self.page_max)


class Retriever(Protocol):
    def retrieve(self, question: str, top_k: int = 4) -> RetrievalResult:
        """Retrieve relevant chunks for a question."""


class DocumentRetriever:
    """Dense retrieval fused with gated BM25 lexical retrieval (reciprocal rank fusion).

    The dense stage is unchanged: Chroma candidates, the distance threshold, and the vector+lexical
    re-score. The lexical stage adds chunks the embedding missed, but only when enough distinctive
    question terms match (see :mod:`src.documents.lexical`), so off-topic questions are still
    refused. With ``hybrid=False`` or no lexical hits the ranking equals the dense-only ranking.
    """

    def __init__(
        self,
        store: DocumentIndexStore,
        max_distance: float | None = None,
        default_top_k: int = 4,
        hybrid: bool = True,
        reranker: Reranker | None = None,
    ) -> None:
        if default_top_k < 1:
            raise ValueError("default_top_k must be at least 1.")
        self.store = store
        self.max_distance = max_distance
        self.default_top_k = default_top_k
        self.hybrid = hybrid
        self.reranker = reranker

    def retrieve(
        self,
        question: str,
        top_k: int = 4,
        filters: RetrievalFilter | None = None,
    ) -> RetrievalResult:
        """Retrieve from one committed generation (contract section 5.1, item 9).

        A store with ``current_generation()`` (the sqlite backend) is read under a generation
        check: the generation is read first, passed as ``expected_generation`` to the dense and
        lexical calls, and read once more after fusion and reranking. A change anywhere retries
        once; a second change returns no evidence, so the answer path refuses without a model call.
        Other backends are read exactly as before.
        """
        if top_k == 4:
            top_k = self.default_top_k
        generation_of = getattr(self.store, "current_generation", None)
        if not callable(generation_of):
            return self._retrieve_once(question, top_k, filters, None)
        for attempt in range(GENERATION_ATTEMPTS):
            generation = generation_of()
            try:
                result = self._retrieve_once(question, top_k, filters, generation)
            except IndexGenerationChanged:
                continue
            if generation_of() == generation:
                return replace(result, generation_retries=attempt, generation=generation)
        LOGGER.warning("retrieval_generation_conflict attempts=%d", GENERATION_ATTEMPTS)
        return RetrievalResult(
            question=question,
            chunks=[],
            generation_retries=GENERATION_ATTEMPTS - 1,
            generation_conflict=True,
        )

    def _retrieve_once(
        self,
        question: str,
        top_k: int,
        filters: RetrievalFilter | None,
        generation: int | None,
    ) -> RetrievalResult:
        pool = max(top_k * 3, top_k)
        where = filters.index_where() if filters is not None else None
        dense_pool = pool
        if filters is not None and filters.has_page_range:
            # Page ranges are applied after the vector query, so look at every chunk.
            dense_pool = max(pool, int(getattr(self.store, "count", lambda: pool)()))
        # Only generation-checked stores receive ``expected_generation``; others run as before.
        query: Callable[..., list[RetrievedChunk]] = self.store.query
        checked: dict[str, int] = {} if generation is None else {"expected_generation": generation}
        raw_candidates = (
            query(question=question, top_k=dense_pool, where=where, **checked)
            if where
            else query(question=question, top_k=dense_pool, **checked)
        )
        if filters is not None and filters.has_page_range:
            raw_candidates = [c for c in raw_candidates if filters.matches(c.metadata)]
        candidates_considered = len(raw_candidates)
        if self.max_distance is not None:
            candidates = [
                chunk
                for chunk in raw_candidates
                if chunk.distance is None or chunk.distance <= self.max_distance
            ]
        else:
            candidates = raw_candidates
        candidates_rejected_by_distance = candidates_considered - len(candidates)

        query_terms = _search_terms(question)
        ranked_candidates = []
        for chunk in candidates:
            lexical_score = _lexical_score(query_terms, chunk.text)
            vector_score = chunk.relevance_score or 0.0
            ranked_candidates.append(
                replace(
                    chunk,
                    relevance_score=(0.75 * vector_score) + (0.25 * lexical_score),
                )
            )
        ranked_candidates.sort(
            key=lambda chunk: chunk.relevance_score or 0.0,
            reverse=True,
        )

        lexical_hits = self._lexical_hits(question, pool, filters, generation)
        ordered, dense_keys = _fuse(ranked_candidates, lexical_hits)
        ordered, reranked, rerank_failed = self._rerank(question, ordered, pool)

        selected: list[RetrievedChunk] = []
        duplicates_skipped = 0
        for chunk in ordered:
            if len(selected) >= top_k:
                break
            if _is_duplicate(chunk, selected):
                duplicates_skipped += 1
                continue
            selected.append(chunk)
        lexical_only_accepted = sum(1 for chunk in selected if _chunk_key(chunk) not in dense_keys)

        LOGGER.info(
            "retrieval_completed candidates_considered=%d candidates_rejected_by_distance=%d "
            "duplicates_skipped=%d lexical_candidates=%d lexical_only_accepted=%d "
            "reranked=%d rerank_failed=%d returned=%d",
            candidates_considered,
            candidates_rejected_by_distance,
            duplicates_skipped,
            len(lexical_hits),
            lexical_only_accepted,
            reranked,
            rerank_failed,
            len(selected),
        )
        return RetrievalResult(
            question=question,
            chunks=selected,
            candidates_considered=candidates_considered,
            candidates_rejected_by_distance=candidates_rejected_by_distance,
            duplicates_skipped=duplicates_skipped,
            lexical_candidates=len(lexical_hits),
            lexical_only_accepted=lexical_only_accepted,
            reranked=reranked,
            rerank_failed=rerank_failed,
        )

    def _rerank(
        self, question: str, ordered: list[RetrievedChunk], pool: int
    ) -> tuple[list[RetrievedChunk], int, int]:
        """Reorder the leading ``pool`` admitted candidates; never add or drop any.

        Returns ``(order, reranked_count, failed)``. A failure (offline model, missing weights, a
        malformed score list) leaves the fused order untouched; only its class name is logged.
        """
        if self.reranker is None or len(ordered) < 2:
            return ordered, 0, 0
        head, tail = ordered[:pool], ordered[pool:]
        try:
            scores = self.reranker.score(question, [chunk.text for chunk in head])
            if len(scores) != len(head):
                raise ValueError("score count mismatch")
        except Exception as exc:  # noqa: BLE001 - degrade to the fused order, never fail retrieval
            LOGGER.warning("reranker_failed error=%s", type(exc).__name__)
            return ordered, 0, 1
        # sorted() is stable, so equal scores keep their fused order.
        order = sorted(range(len(head)), key=lambda index: -scores[index])
        return [head[index] for index in order] + tail, len(head), 0

    def _lexical_hits(
        self,
        question: str,
        pool: int,
        filters: RetrievalFilter | None,
        generation: int | None = None,
    ) -> list[RetrievedChunk]:
        search = getattr(self.store, "lexical_search", None) if self.hybrid else None
        if not callable(search):
            return []
        arguments: dict[str, object] = {}
        if filters is not None:
            arguments = {
                "filename": filters.filename,
                "page_min": filters.page_min,
                "page_max": filters.page_max,
            }
        if generation is not None:
            arguments["expected_generation"] = generation
        return [chunk for chunk, _score in search(question, pool, **arguments)]

    def clear(self) -> None:
        """Delete every indexed chunk in this collection's store (UI-5, #153).

        Chroma drops and recreates its collection; pgvector deletes the scope's rows. A store that
        cannot clear itself refuses, so a deletion never reports success while data remains.
        """
        reset = getattr(self.store, "reset", None)
        if not callable(reset):
            raise TypeError("This document store cannot delete its chunks.")
        reset()

    def purge(self) -> None:
        """Delete persisted rows when the store keeps them outside the workspace directory."""
        purge = getattr(self.store, "purge", None)
        if callable(purge):
            purge()

    def retire(self) -> None:
        """Retire the index before its directory is removed (contract section 5.1, item 9).

        Only the sqlite backend has retirement: it commits ``state = retired``, drops the path's
        cached vectors and closes, so no store object in any process answers from it again.
        Other backends have nothing to retire; their deletion is unchanged.
        """
        retire = getattr(self.store, "retire", None)
        if callable(retire):
            retire()

    def close(self) -> None:
        self.store.close()


RRF_K = 60


def _chunk_key(chunk: RetrievedChunk) -> tuple:
    metadata = chunk.metadata
    return (
        metadata.get("document_id"),
        metadata.get("filename"),
        metadata.get("page_number"),
        metadata.get("chunk_index"),
        chunk.text,
    )


def _fuse(
    dense: list[RetrievedChunk], lexical: list[RetrievedChunk]
) -> tuple[list[RetrievedChunk], set[tuple]]:
    """Reciprocal rank fusion. Identical to ``dense`` order when there are no lexical hits."""
    dense_keys = {_chunk_key(chunk) for chunk in dense}
    if not lexical:
        return list(dense), dense_keys
    scores: dict[tuple, float] = {}
    by_key: dict[tuple, RetrievedChunk] = {}
    first_seen: dict[tuple, int] = {}
    for rank, chunk in enumerate(dense, start=1):
        key = _chunk_key(chunk)
        scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
        by_key.setdefault(key, chunk)
        first_seen.setdefault(key, len(first_seen))
    for rank, chunk in enumerate(lexical, start=1):
        key = _chunk_key(chunk)
        scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
        by_key.setdefault(key, chunk)  # a dense copy (with distance) wins over the lexical one
        first_seen.setdefault(key, len(first_seen))
    order = sorted(scores, key=lambda key: (-scores[key], first_seen[key]))
    return [by_key[key] for key in order], dense_keys


def _search_terms(text: str) -> set[str]:
    return {term for term in re.findall(r"[a-z0-9]+", text.lower()) if len(term) > 2}


def _lexical_score(query_terms: set[str], text: str) -> float:
    if not query_terms:
        return 0.0
    document_terms = _search_terms(text)
    return len(query_terms.intersection(document_terms)) / len(query_terms)


def _is_duplicate(chunk: RetrievedChunk, selected: list[RetrievedChunk]) -> bool:
    """Whether chunk substantially overlaps a chunk already selected.

    Retrieved chunks can come from an overlapping sliding-window split of the
    same document, so multiple near-duplicate restatements can all score
    highly for the same question. This keeps result diversity instead of
    returning several chunks that say nearly the same thing.
    """
    chunk_terms = _search_terms(chunk.text)
    if not chunk_terms:
        return False
    for other in selected:
        other_terms = _search_terms(other.text)
        if not other_terms:
            continue
        overlap = len(chunk_terms & other_terms) / len(chunk_terms | other_terms)
        if overlap >= _DUPLICATE_OVERLAP_THRESHOLD:
            return True
    return False
