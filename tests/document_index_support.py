"""Shared helpers for the SQLite document index tests (ADR 0027, SEC-2 S1).

The float64 reference here is deliberately independent of ``src.documents.sqlite_index``: it
normalises, widens and sorts with its own few lines of NumPy, so a defect in the store's kernel,
normalisation or ranking cannot also hide in the reference (contract section 7).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np

from src.documents.chunker import DocumentChunk
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache

TAU = 1e-6
MODEL = "lookup-test-v1"
SCOPE = "tenant-a/workspace-1"


class LookupEmbedder:
    """Returns exactly the vector registered for a text, so tests control every input."""

    name = MODEL

    def __init__(self, vectors: dict[str, Any] | None = None) -> None:
        self.vectors: dict[str, Any] = dict(vectors or {})
        self.calls = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [list(map(float, self.vectors[text])) for text in texts]


def chunks_for(
    vectors: Any,
    embedder: LookupEmbedder,
    *,
    prefix: str = "c",
    filenames: Sequence[str | None] | None = None,
) -> list[DocumentChunk]:
    """One chunk per vector; text ``<prefix><i>`` is registered with the embedder."""
    chunks = []
    for index, vector in enumerate(vectors):
        text = f"{prefix}{index}"
        embedder.vectors[text] = vector
        filename = filenames[index] if filenames is not None else "doc.pdf"
        metadata: dict[str, str | int] = {"chunk_index": index, "page_number": 1 + index % 7}
        if filename is not None:
            metadata["filename"] = filename
        chunks.append(DocumentChunk(id=f"{prefix}-id-{index}", text=text, metadata=metadata))
    return chunks


def open_store(
    path: Path,
    embedder: LookupEmbedder,
    *,
    cache: VectorCache,
    scope: str = SCOPE,
    key: bytes | None = None,
    model: str = MODEL,
    read_only: bool = False,
) -> SqliteDocumentStore:
    return SqliteDocumentStore(
        path,
        embedder,
        scope=scope,
        embedding_model=model,
        encryption_key=key,
        read_only=read_only,
        cache=cache,
    )


def unit_float32(vectors: np.ndarray) -> np.ndarray:
    """Independent float64 normalisation, stored as little-endian float32."""
    matrix = np.asarray(vectors, dtype=np.float64)
    norms = np.linalg.norm(matrix, axis=-1, keepdims=True)
    return (matrix / np.where(norms > 0, norms, 1.0)).astype("<f4")


def reference(
    stored: np.ndarray,
    query: Any,
    ids: Sequence[str],
    allowed: Iterable[int] | None = None,
) -> list[tuple[str, float]]:
    """Exact float64 ground truth: widen the float32 unit vectors, ``1 - dot``, stable sort."""
    unit = unit_float32(np.asarray(stored))
    q: np.ndarray = unit_float32(np.asarray(query)[None, :])[0].astype(np.float64)
    distances = 1.0 - unit.astype(np.float64) @ q
    rows = range(len(ids)) if allowed is None else sorted(allowed)
    ordered = sorted(rows, key=lambda row: (distances[row], row))
    return [(ids[row], float(distances[row])) for row in ordered]


def check_r1(
    result: Sequence[tuple[str, float]],
    ref: Sequence[tuple[str, float]],
    top_k: int,
    *,
    tau: float = TAU,
    rank_window: float = 2 * TAU,
) -> None:
    """Contract section 7, R1: distance within τ; order and membership exact outside 2τ ties."""
    ref_distance = dict(ref)
    assert len(result) == min(top_k, len(ref)), (len(result), top_k, len(ref))
    for chunk_id, distance in result:
        assert abs(distance - ref_distance[chunk_id]) <= tau, (chunk_id, distance)
    if not result:
        return
    kth = ref[min(top_k, len(ref)) - 1][1]
    expected = {chunk_id for chunk_id, _ in ref[:top_k]}
    for chunk_id in expected.symmetric_difference(chunk_id for chunk_id, _ in result):
        assert abs(ref_distance[chunk_id] - kth) <= rank_window, ("membership", chunk_id)
    for earlier in range(len(result)):
        for later in range(earlier + 1, len(result)):
            first, second = result[earlier][0], result[later][0]
            assert ref_distance[first] <= ref_distance[second] + rank_window, (
                "order",
                first,
                second,
            )


def tamper(path: Path, *statements: tuple[str, tuple]) -> None:
    """Rewrite a closed plaintext index directly, as corruption or an attacker would."""
    with closing(sqlite3.connect(path)) as connection:
        for sql, params in statements:
            connection.execute(sql, params)
        connection.commit()


def sqlite_test_store(
    directory: Path, embedder: Any, *, model: str = "test-embedder", scope: str = SCOPE
) -> SqliteDocumentStore:
    """A real sqlite document index under ``directory``.

    The retrieval, pipeline and job suites used a Chroma store here until SEC-2 S5 removed it; each
    store gets its own vector cache, so tests never share cached state.
    """
    return open_store(
        directory / "index.sqlite3", embedder, cache=VectorCache(64), scope=scope, model=model
    )
