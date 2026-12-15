"""Bounded, content-free in-memory reuse for document embeddings."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from threading import Lock
from typing import Any

import numpy as np
import numpy.typing as npt

from src.documents.embedding import (
    TextEmbedder,
    embedding_matrix,
    is_array_native,
)
from src.utils.hashing import sha256_bytes

CacheObserver = Callable[[int, int, int], None]
CacheKey = tuple[str, str, str, str]


class EmbeddingVectorCache:
    """LRU of vectors keyed by workspace, immutable model identity, and text digest.

    Source text is never retained. Workspace scope is stricter than tenant-only scope and lets
    deletion/expiry remove every derived vector without affecting another workspace.

    Each vector is held as its own read-only float64 array: widening float16/32 to float64 and
    Python floats to float64 is exact, so ``get`` returns the numbers that were ``put``. Nothing
    outside the cache can write to a stored array, and callers always receive a copy.
    """

    def __init__(self, max_entries: int = 10_000) -> None:
        if max_entries <= 0:
            raise ValueError("Embedding cache size must be positive.")
        self._max_entries = max_entries
        self._lock = Lock()
        self._vectors: OrderedDict[CacheKey, npt.NDArray[np.float64]] = OrderedDict()

    def get(self, key: CacheKey) -> list[float] | None:
        stored = self._get_stored(key)
        return None if stored is None else stored.tolist()

    def _get_stored(self, key: CacheKey) -> npt.NDArray[np.float64] | None:
        """The stored read-only array itself (no copy): only for copying into a result."""
        with self._lock:
            vector = self._vectors.get(key)
            if vector is None:
                return None
            self._vectors.move_to_end(key)
            return vector

    def put(self, key: CacheKey, vector: Sequence[float] | npt.NDArray[Any]) -> None:
        # A list is converted value by value with ``float`` as before SEC-2 S3, so a malformed
        # provider value (``None``, a nested list) still raises instead of becoming NaN.
        values = vector if isinstance(vector, np.ndarray) else [float(value) for value in vector]
        stored = np.array(values, dtype=np.float64, order="C")
        if stored.ndim != 1:
            raise ValueError("A cached embedding must be one-dimensional.")
        stored.setflags(write=False)
        with self._lock:
            self._vectors[key] = stored
            self._vectors.move_to_end(key)
            while len(self._vectors) > self._max_entries:
                self._vectors.popitem(last=False)

    def delete_workspace(self, tenant_id: str, workspace_id: str) -> None:
        with self._lock:
            keys = [key for key in self._vectors if key[0] == tenant_id and key[1] == workspace_id]
            for key in keys:
                del self._vectors[key]

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._vectors)


class CachingTextEmbedder:
    """TextEmbedder decorator that stores vectors but never input text.

    It is array-native exactly when the embedder it wraps is (``ArrayTextEmbedder``), so wrapping
    never turns a list embedder's output into per-batch array conversions.
    """

    def __init__(
        self,
        inner: TextEmbedder,
        cache: EmbeddingVectorCache,
        *,
        tenant_id: str,
        workspace_id: str,
        model_identity: str,
        observer: CacheObserver | None = None,
    ) -> None:
        self._inner = inner
        self._cache = cache
        self._tenant_id = tenant_id
        self._workspace_id = workspace_id
        self._model_identity = model_identity
        self._observer = observer

    @property
    def array_native(self) -> bool:
        return is_array_native(self._inner)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return [vector.tolist() for vector in self._resolve(texts, array=False)]

    def embed_array(self, texts: list[str]) -> npt.NDArray[np.float64]:
        if not self.array_native:
            raise TypeError("The wrapped embedder is not array-native.")
        if not texts:
            return np.empty((0, 0), dtype=np.float64)
        rows = self._resolve(texts, array=True)
        widths = {row.shape[0] for row in rows}
        if len(widths) != 1:
            raise ValueError("Embeddings in one replacement must share one dimension.")
        matrix: npt.NDArray[np.float64] = np.empty((len(rows), widths.pop()), dtype=np.float64)
        for position, row in enumerate(rows):
            matrix[position] = row
        return matrix

    def _resolve(self, texts: list[str], *, array: bool) -> list[npt.NDArray[np.float64]]:
        """Stored read-only rows, one per text; misses are generated once per distinct text."""
        results: list[npt.NDArray[np.float64] | None] = [None] * len(texts)
        missing: OrderedDict[str, tuple[str, list[int]]] = OrderedDict()
        hits = 0
        for position, text in enumerate(texts):
            digest = sha256_bytes(text.encode("utf-8"))
            cached = self._cache._get_stored(self._key(digest))
            if cached is not None:
                results[position] = cached
                hits += 1
                continue
            if digest in missing:
                missing[digest][1].append(position)
            else:
                missing[digest] = (text, [position])

        if missing:
            wanted = [text for text, _ in missing.values()]
            generated: Sequence[Any]
            inner = self._inner
            if array and is_array_native(inner):
                generated = embedding_matrix(
                    inner,
                    wanted,
                    count_error="Embedding provider returned an unexpected vector count.",
                )
            else:
                generated = self._inner.embed_texts(wanted)
            if len(generated) != len(missing):
                raise ValueError("Embedding provider returned an unexpected vector count.")
            for (digest, (_, positions)), vector in zip(missing.items(), generated, strict=True):
                key = self._key(digest)
                self._cache.put(key, vector)
                stored = self._cache._get_stored(key)
                if stored is None:  # evicted at once by a concurrent put: keep a private copy
                    stored = np.array(vector, dtype=np.float64, order="C")
                    stored.setflags(write=False)
                for position in positions:
                    results[position] = stored

        if self._observer is not None:
            self._observer(hits, len(missing), self._cache.entry_count)
        if any(vector is None for vector in results):
            raise RuntimeError("Embedding cache failed to resolve every input.")
        return [vector for vector in results if vector is not None]

    def _key(self, digest: str) -> CacheKey:
        return (
            self._tenant_id,
            self._workspace_id,
            self._model_identity,
            digest,
        )
