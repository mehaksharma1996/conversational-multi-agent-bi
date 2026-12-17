"""R6: the distance threshold accepts and rejects exactly what the float64 reference does.

Contract section 7, R6: at the production threshold ``0.7`` and at the contract test's ``0.01`` and
``2.0``, the store returns the same accept/reject set as the exact float64 reference, except for
chunks whose reference distance lies within τ of the threshold. Rows are placed at controlled
cosine distances from each query, including just inside and just outside every threshold, so the
comparison is never vacuous. Synthetic vectors and a fixed synthetic key only.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from src.documents.chunker import DocumentChunk
from src.documents.sqlite_index import VectorCache
from tests.document_index_support import TAU, LookupEmbedder, chunks_for, open_store, reference

THRESHOLDS = (0.7, 0.01, 2.0)
KEY = bytes(range(32))  # fixed synthetic key; not a secret
OFFSETS = (0.0, 1e-7, -1e-7, 5e-7, -5e-7, 3e-6, -3e-6, 1e-4, -1e-4, 1e-2, -1e-2)


def _at_distance(query: np.ndarray, rng: np.random.Generator, distance: float) -> np.ndarray:
    """A unit vector whose cosine distance to the unit ``query`` is ``distance`` (in [0, 2])."""
    other = rng.standard_normal(query.shape[0])
    other -= other.dot(query) * query
    other /= np.linalg.norm(other)
    cosine = 1.0 - distance
    return cosine * query + np.sqrt(max(0.0, 1.0 - cosine * cosine)) * other


def _fixture(dimensions: int) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    rng = np.random.default_rng(6_000 + dimensions)
    queries: dict[str, np.ndarray] = {}
    rows: list[np.ndarray] = []
    for trial in range(3):
        query = rng.standard_normal(dimensions)
        query /= np.linalg.norm(query)
        queries[f"q{trial}"] = query
        targets: list[float] = [float(x) for x in np.linspace(0.0, 2.0, 41)]
        for threshold in THRESHOLDS:
            targets += [min(2.0, max(0.0, threshold + offset)) for offset in OFFSETS]
        rows += [_at_distance(query, rng, target) for target in targets]
    rows += list(rng.standard_normal((60, dimensions)))
    return np.array(rows), queries


@pytest.mark.parametrize("dimensions", [64, 384])
@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_r6_threshold_accept_set_matches_the_reference(
    tmp_path: Path, dimensions: int, key: bytes | None
) -> None:
    stored, queries = _fixture(dimensions)
    embedder = LookupEmbedder()
    chunks = [
        DocumentChunk(id=c.id, text=c.text, metadata={**c.metadata, "_id": c.id})
        for c in chunks_for(stored, embedder)
    ]
    ids = [c.id for c in chunks]
    store = open_store(tmp_path / "index.sqlite3", embedder, cache=VectorCache(64), key=key)
    store.replace_chunks(chunks)
    near_threshold_rows = 0
    try:
        for name, query in queries.items():
            embedder.vectors[name] = query
            ref = dict(reference(stored, query, ids))
            for threshold in THRESHOLDS:
                returned = store.query(name, top_k=len(ids), max_distance=threshold)
                accepted = {str(chunk.metadata["_id"]) for chunk in returned}
                expected = {chunk_id for chunk_id, d in ref.items() if d <= threshold}
                near = {chunk_id for chunk_id, d in ref.items() if abs(d - threshold) <= TAU}
                near_threshold_rows += len(near)
                assert accepted ^ expected <= near, (name, threshold)
                # Not vacuous: rows clearly inside and clearly outside are both present,
                # except at 2.0, the largest possible cosine distance, where all are inside.
                assert any(d <= threshold - 1e-4 for d in ref.values())
                if threshold < 2.0:
                    assert any(d > threshold + 1e-4 for d in ref.values())
                    assert expected - near and set(ref) - expected - near
                else:
                    assert set(ids) - accepted <= near
                for chunk in returned:
                    assert chunk.distance is not None and chunk.distance <= threshold
    finally:
        store.close()
    assert near_threshold_rows > 0
