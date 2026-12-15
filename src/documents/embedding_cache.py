"""Bounded, content-free in-memory reuse for document embeddings."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from threading import Lock
from typing import Any, Final
from weakref import WeakValueDictionary

import numpy as np
import numpy.typing as npt

from src.documents.embedding import (
    EmbeddingError,
    TextEmbedder,
    embedding_matrix,
    is_array_native,
)
from src.utils.hashing import sha256_bytes

CacheObserver = Callable[[int, int, int], None]
CacheKey = tuple[str, str, str, str]


# Keys handled per lock acquisition by the batched operations. A whole 5,000-text replacement
# under one acquisition would hold the lock for milliseconds while every query's single lookup
# waits; per-key acquisition costs ~0.2 us each (measured). 512 keys hold it for well under
# 1 ms (SEC-2 S3).
LOCK_BATCH_KEYS: Final = 512


def _row_bytes(vector: Sequence[float] | npt.NDArray[Any]) -> bytes:
    """One embedding as native float64 bytes, converted as ``put`` always has.

    A list is converted value by value with ``float`` as before SEC-2 S3, so a malformed provider
    value (``None``, a nested list) still raises instead of becoming NaN.
    """
    values = vector if isinstance(vector, np.ndarray) else [float(value) for value in vector]
    stored = np.array(values, dtype=np.float64, order="C")
    if stored.ndim != 1:
        raise ValueError("A cached embedding must be one-dimensional.")
    return stored.tobytes()


def _matrix_row_bytes(matrix: npt.NDArray[np.float64]) -> list[bytes]:
    """Each row of a C-contiguous float64 matrix as its own ``bytes``, in one C-level call."""
    rows, width = matrix.shape
    if width == 0:
        return [b""] * rows
    row_bytes: list[bytes] = matrix.view(np.dtype((np.void, width * 8))).ravel().tolist()
    return row_bytes


def _vector(stored: bytes) -> npt.NDArray[np.float64]:
    """A read-only float64 view of stored bytes (``bytes`` cannot be written through)."""
    return np.frombuffer(stored, dtype=np.float64)


class _Generation:
    """Referenced only by active calls or by a live, workspace-bound store."""

    retired = False

    def check(self) -> None:
        if self.retired:
            raise EmbeddingError("The workspace embedding operation was cancelled.")


class EmbeddingVectorCache:
    """LRU of vectors keyed by workspace, immutable model identity, and text digest.

    Source text is never retained. Workspace scope is stricter than tenant-only scope and lets
    deletion/expiry remove every derived vector without affecting another workspace.

    Each vector is held as an immutable ``bytes`` object of native float64 values: widening
    float16/32 and Python floats to float64 is exact, so ``get`` returns the numbers that were
    ``put``. Nothing can write to a stored vector, and callers always receive a copy. The bound is
    ``max_entries`` vectors, as before; every entry owns only its own bytes.
    """

    def __init__(self, max_entries: int = 10_000) -> None:
        if max_entries <= 0:
            raise ValueError("Embedding cache size must be positive.")
        self._max_entries = max_entries
        self._lock = Lock()
        self._vectors: OrderedDict[CacheKey, bytes] = OrderedDict()

        self._generations: WeakValueDictionary[tuple[str, str], _Generation] = WeakValueDictionary()

    def _admit(self, tenant: str, workspace: str) -> _Generation:
        scope = (tenant, workspace)
        with self._lock:
            generation = self._generations.get(scope)
            if generation is None:
                generation = _Generation()
                self._generations[scope] = generation
            return generation

    def get(self, key: CacheKey) -> list[float] | None:
        stored = self._get_many([key])[0]
        return None if stored is None else _vector(stored).tolist()

    def _get_stored(self, key: CacheKey) -> npt.NDArray[np.float64] | None:
        """A read-only view of the stored vector (no copy): only for copying into a result."""
        stored = self._get_many([key])[0]
        return None if stored is None else _vector(stored)

    def _get_many(self, keys: Sequence[CacheKey]) -> list[bytes | None]:
        """Look up ``keys`` in order; every hit becomes most recently used, as ``get`` does."""
        found: list[bytes | None] = []
        vectors = self._vectors
        for start in range(0, len(keys), LOCK_BATCH_KEYS):
            with self._lock:
                for key in keys[start : start + LOCK_BATCH_KEYS]:
                    stored = vectors.get(key)
                    if stored is not None:
                        vectors.move_to_end(key)
                    found.append(stored)
        return found

    def put(self, key: CacheKey, vector: Sequence[float] | npt.NDArray[Any]) -> None:
        generation = self._admit(key[0], key[1])
        self._put_many([key], [_row_bytes(vector)], generation)

    def _put_many(
        self, keys: Sequence[CacheKey], rows: Sequence[bytes], generation: _Generation
    ) -> None:
        """Store each key's bytes in order, evicting least recently used beyond the bound."""
        if len(keys) != len(rows):
            raise ValueError("Embedding cache keys and vectors must pair up.")
        vectors = self._vectors
        for start in range(0, len(keys), LOCK_BATCH_KEYS):
            with self._lock:
                generation.check()
                for key, stored in zip(
                    keys[start : start + LOCK_BATCH_KEYS],
                    rows[start : start + LOCK_BATCH_KEYS],
                    strict=True,
                ):
                    vectors[key] = stored
                    vectors.move_to_end(key)
                while len(vectors) > self._max_entries:
                    vectors.popitem(last=False)

    def delete_workspace(self, tenant_id: str, workspace_id: str) -> None:
        with self._lock:
            generation = self._generations.pop((tenant_id, workspace_id), None)
            if generation is not None:
                generation.retired = True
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

    Both paths resolve a call in bulk: identical texts are hashed once, lookups and stores take
    the cache lock once per ``LOCK_BATCH_KEYS`` keys, misses go to the inner embedder in one call,
    and the array result is assembled by NumPy rather than row by row (SEC-2 S3, P13 on the API
    path). Keys, scope, eviction and the values returned are those of the per-text version.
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
        bind_workspace: bool = False,
    ) -> None:
        self._inner = inner
        self._cache = cache
        self._tenant_id = tenant_id
        self._workspace_id = workspace_id
        self._model_identity = model_identity
        self._observer = observer
        # Application stores span multiple provider batches. A retired store must never
        # join the next generation, even if the same workspace identifier is reused.
        self._bound = cache._admit(tenant_id, workspace_id) if bind_workspace else None

    def _admit(self) -> _Generation:
        generation = self._bound or self._cache._admit(self._tenant_id, self._workspace_id)
        generation.check()
        return generation

    @property
    def array_native(self) -> bool:
        return is_array_native(self._inner)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        generation = self._admit()
        unique_rows, inverse, _ = self._resolve(texts, generation, array=False)
        result = [_vector(unique_rows[index]).tolist() for index in inverse]
        generation.check()
        return result

    def embed_array(self, texts: list[str]) -> npt.NDArray[np.float64]:
        if not self.array_native:
            raise TypeError("The wrapped embedder is not array-native.")
        if not texts:
            return np.empty((0, 0), dtype=np.float64)
        generation = self._admit()
        result = self._array_result(texts, generation)
        generation.check()
        return result

    def _array_result(self, texts: list[str], generation: _Generation) -> npt.NDArray[np.float64]:
        unique_rows, inverse, generated = self._resolve(texts, generation, array=True)
        if generated is not None and len(inverse) == len(unique_rows) == generated.shape[0]:
            # Every text was a distinct miss: ``generated`` is already this call's own copy, in
            # input order (the cache holds separate ``bytes``), so it is returned as it is. This
            # relies on ``embedding_matrix`` copying the provider's array; a test pins it.
            return generated
        widths = set(map(len, unique_rows))
        if len(widths) != 1:
            raise ValueError("Embeddings in one replacement must share one dimension.")
        width = widths.pop() // 8
        if width == 0:
            return np.empty((len(inverse), 0), dtype=np.float64)
        # One copy, in input order, into a buffer only this result references: writable and
        # private to the caller; the stored ``bytes`` are never exposed.
        buffer = bytearray().join([unique_rows[index] for index in inverse])
        result: npt.NDArray[np.float64] = np.frombuffer(buffer, dtype=np.float64).reshape(-1, width)
        return result

    def _resolve(
        self, texts: list[str], generation: _Generation, *, array: bool
    ) -> tuple[list[bytes], list[int], npt.NDArray[np.float64] | None]:
        """Stored bytes per distinct text, each input's index into them, and any new matrix.

        Misses are generated once per distinct text, in first-occurrence order. The matrix is
        returned only on the array path when every distinct text was a miss.
        """
        positions: dict[str, int] = {}
        inverse = [positions.setdefault(text, len(positions)) for text in texts]
        distinct = list(positions)
        keys = list(map(self._key, map(_text_digest, distinct)))
        if len(distinct) == len(texts):
            found = self._cache._get_many(keys)
        else:
            # Repeated texts: look up in order of last occurrence, so recency (and therefore LRU
            # eviction order) is exactly that of one lookup per input text.
            recency = [positions[text] for text in reversed(dict.fromkeys(reversed(texts)))]
            found = [None] * len(distinct)
            for index, stored in zip(
                recency, self._cache._get_many([keys[index] for index in recency]), strict=True
            ):
                found[index] = stored
        missing = [index for index, stored in enumerate(found) if stored is None]
        generated: npt.NDArray[np.float64] | None = None
        if missing:
            wanted = [distinct[index] for index in missing]
            generation.check()
            inner = self._inner
            if array and is_array_native(inner):
                matrix = embedding_matrix(
                    inner,
                    wanted,
                    count_error="Embedding provider returned an unexpected vector count.",
                )
                generated = np.ascontiguousarray(matrix, dtype=np.float64)
                new_rows = _matrix_row_bytes(generated)
            else:
                vectors = inner.embed_texts(wanted)
                if len(vectors) != len(wanted):
                    raise ValueError("Embedding provider returned an unexpected vector count.")
                new_rows = list(map(_row_bytes, vectors))
            self._cache._put_many([keys[index] for index in missing], new_rows, generation)
            for index, stored in zip(missing, new_rows, strict=True):
                found[index] = stored
            if len(missing) != len(distinct):
                generated = None
        if missing:
            generated_set = set(missing)
            hits = sum(1 for index in inverse if index not in generated_set)
        else:
            hits = len(texts)
        if self._observer is not None:
            self._observer(hits, len(missing), self._cache.entry_count)
        unique_rows = [stored for stored in found if stored is not None]
        if len(unique_rows) != len(distinct):
            raise RuntimeError("Embedding cache failed to resolve every input.")
        return unique_rows, inverse, generated

    def _key(self, digest: str) -> CacheKey:
        return (
            self._tenant_id,
            self._workspace_id,
            self._model_identity,
            digest,
        )


def _text_digest(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))
