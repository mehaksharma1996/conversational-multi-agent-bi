"""SEC-2 S3: compare successful cache calls with the per-text version and pin failure semantics.

``_ReferenceCache`` below is the pre-batching algorithm (one locked lookup per input text, misses
generated once per distinct text in first-occurrence order, one locked store per miss) kept as an
oracle. Every scenario compares results, inner calls, observer counts and the cache's LRU order.
"""

from __future__ import annotations

import random
import threading
from collections import OrderedDict
from typing import Any, cast

import numpy as np
import pytest

import src.documents.embedding_cache as embedding_cache
from src.documents.embedding_cache import CachingTextEmbedder, EmbeddingVectorCache
from src.utils.hashing import sha256_bytes

DIMS = 6


def _vector(text: str, model: str = "m") -> np.ndarray:
    seed = int(sha256_bytes(f"{model}:{text}".encode())[:8], 16)
    return np.random.default_rng(seed).standard_normal(DIMS).astype(np.float32)


class _ArrayInner:
    """Array-native embedder that records calls and reuses (then scribbles on) its buffer."""

    array_native = True

    def __init__(self, model: str = "m", fail_on: str | None = None) -> None:
        self.model = model
        self.fail_on = fail_on
        self.calls: list[list[str]] = []
        self._buffer: np.ndarray | None = None

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_on in texts:
            raise RuntimeError("provider failed")
        return [_vector(text, self.model).tolist() for text in texts]

    def embed_array(self, texts: list[str]) -> np.ndarray:
        self.calls.append(list(texts))
        if self.fail_on in texts:
            raise RuntimeError("provider failed")
        if self._buffer is not None:
            self._buffer[...] = 1e30  # a provider reusing its output buffer
        self._buffer = np.stack([_vector(text, self.model) for text in texts])
        return self._buffer


class _ListInner(_ArrayInner):
    array_native = False


class _ReferenceCache:
    """The per-text algorithm before batching, as an oracle (no thread safety needed)."""

    def __init__(self, max_entries: int) -> None:
        self.max_entries = max_entries
        self.vectors: OrderedDict[tuple[str, ...], list[float]] = OrderedDict()

    def resolve(self, texts: list[str], scope: tuple[str, str, str], inner: Any) -> tuple:
        results: list[list[float] | None] = [None] * len(texts)
        missing: OrderedDict[str, tuple[str, list[int]]] = OrderedDict()
        hits = 0
        for position, text in enumerate(texts):
            digest = sha256_bytes(text.encode("utf-8"))
            key = (*scope, digest)
            if key in self.vectors:
                self.vectors.move_to_end(key)
                results[position] = self.vectors[key]
                hits += 1
            elif digest in missing:
                missing[digest][1].append(position)
            else:
                missing[digest] = (text, [position])
        if missing:
            generated = [_vector(text, inner.model).tolist() for text, _ in missing.values()]
            for (digest, (_, positions)), vector in zip(missing.items(), generated, strict=True):
                key = (*scope, digest)
                self.vectors[key] = [float(value) for value in vector]
                self.vectors.move_to_end(key)
                while len(self.vectors) > self.max_entries:
                    self.vectors.popitem(last=False)
                for position in positions:
                    results[position] = [float(value) for value in vector]
        return results, hits, len(missing), [text for text, _ in missing.values()]


def _caching(
    inner: Any,
    cache: EmbeddingVectorCache,
    *,
    observed: list | None = None,
    tenant: str = "t",
    workspace: str = "w",
    model: str = "m",
) -> CachingTextEmbedder:
    return CachingTextEmbedder(
        inner,
        cache,
        tenant_id=tenant,
        workspace_id=workspace,
        model_identity=model,
        observer=None if observed is None else lambda *counts: observed.append(counts),
    )


def _check_against_reference(calls: list[list[str]], max_entries: int, *, array: bool) -> None:
    cache, reference = EmbeddingVectorCache(max_entries), _ReferenceCache(max_entries)
    inner = _ArrayInner() if array else _ListInner()
    observed: list[tuple[int, int, int]] = []
    embedder = _caching(inner, cache, observed=observed)
    for texts in calls:
        inner.calls.clear()
        got = embedder.embed_array(texts) if array else embedder.embed_texts(texts)
        expected, hits, misses, generated = reference.resolve(texts, ("t", "w", "m"), inner)
        if array:
            assert isinstance(got, np.ndarray) and got.dtype == np.float64
            assert got.flags.c_contiguous and got.flags.writeable
            owner: Any = got
            while isinstance(owner, np.ndarray) and owner.base is not None:
                owner = owner.base
            if isinstance(owner, memoryview):
                owner = owner.obj
            assert isinstance(owner, np.ndarray) or type(owner) is bytearray  # private result
            got = got.tolist()
        assert got == expected  # values and output order
        assert inner.calls == ([generated] if generated else [])
        assert observed[-1] == (hits, misses, len(reference.vectors))
        assert list(cache._vectors) == list(reference.vectors)  # identical LRU order
        stored = cast(dict[tuple[str, ...], bytes], cache._vectors)
        assert all(
            np.frombuffer(stored[key], dtype=np.float64).tolist() == value
            for key, value in reference.vectors.items()
        )


SCENARIOS = {
    "all misses": [["a", "b", "c", "d"]],
    "all hits": [["a", "b", "c"], ["c", "a", "b"]],
    "mixed": [["a", "b"], ["b", "c", "a", "d"]],
    "duplicates": [["a", "a", "b", "a"], ["b", "c", "b", "a", "c"]],
    "duplicate hits reorder recency": [["a", "b", "c"], ["a", "b", "a", "d"], ["e", "f"]],
    "evicting within one call": [["a", "b", "c", "d", "e", "f", "g"], ["a", "g", "h"]],
}


@pytest.mark.parametrize("array", [True, False], ids=["array", "list"])
@pytest.mark.parametrize("max_entries", [3, 5, 100])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_batched_resolution_matches_the_per_text_reference(
    scenario: str, max_entries: int, array: bool
) -> None:
    _check_against_reference(SCENARIOS[scenario], max_entries, array=array)


@pytest.mark.parametrize("lock_batch", [1, 2, 3, 512])
def test_randomised_calls_match_the_reference_across_lock_batches(
    monkeypatch: pytest.MonkeyPatch, lock_batch: int
) -> None:
    monkeypatch.setattr(embedding_cache, "LOCK_BATCH_KEYS", lock_batch)
    rng = random.Random(lock_batch)
    vocabulary = [f"text {index}" for index in range(40)]
    calls = [[rng.choice(vocabulary) for _ in range(rng.randint(1, 30))] for _ in range(60)]
    for array in (True, False):
        _check_against_reference(calls, 17, array=array)


def test_bulk_lookups_and_stores_cross_lock_batch_boundaries() -> None:
    cache = EmbeddingVectorCache(5_000)
    inner = _ArrayInner()
    embedder = _caching(inner, cache)
    texts = [f"chunk {index}" for index in range(1_300)]  # > 2 x LOCK_BATCH_KEYS
    first = embedder.embed_array(texts)
    second = embedder.embed_array(texts)
    assert len(inner.calls) == 1 and cache.entry_count == 1_300
    assert np.array_equal(first, second)
    assert first.tolist() == [_vector(text).astype(np.float64).tolist() for text in texts]


def test_model_tenant_and_workspace_scopes_never_share_vectors() -> None:
    cache = EmbeddingVectorCache(100)
    base = _caching(_ArrayInner("m"), cache).embed_array(["x", "y"])
    scopes = (("t", "w", "other"), ("t2", "w", "m"), ("t", "w2", "m"))
    for tenant, workspace, model in scopes:
        inner = _ArrayInner(model)
        got = _caching(inner, cache, tenant=tenant, workspace=workspace, model=model).embed_array(
            ["x", "y"]
        )
        assert inner.calls == [["x", "y"]]  # a miss in every other scope
        assert got.tolist() == np.stack([_vector("x", model), _vector("y", model)]).tolist()
    assert not np.array_equal(
        base, _caching(_ArrayInner("other"), cache, model="other").embed_array(["x", "y"])
    )
    cache.delete_workspace("t", "w")
    inner = _ArrayInner()
    _caching(inner, cache).embed_array(["x"])
    assert inner.calls == [["x"]]  # purged with its workspace
    other = _ArrayInner()
    _caching(other, cache, workspace="w2").embed_array(["x"])
    assert other.calls == []  # the other workspace kept its entries


def test_results_and_stored_vectors_are_isolated_from_callers_and_providers() -> None:
    cache = EmbeddingVectorCache(100)
    inner = _ArrayInner()
    embedder = _caching(inner, cache)
    texts = ["a", "b", "a"]
    first = embedder.embed_array(texts)  # all distinct misses would be returned as generated
    expected = first.copy()
    first[...] = np.nan  # the caller owns its result
    embedder.embed_array(["c"])  # the provider overwrites its previous buffer
    assert embedder.embed_array(texts).tolist() == expected.tolist()
    fresh = embedder.embed_array(["d", "e"])  # the distinct-miss fast path
    assert inner._buffer is not None and not np.shares_memory(fresh, inner._buffer)
    snapshot = fresh.copy()
    embedder.embed_array(["f"])  # the provider overwrites the buffer it returned for d, e
    assert np.array_equal(fresh, snapshot)  # the caller's fast-path result is its own copy
    fresh[...] = -1.0
    assert (
        embedder.embed_array(["d", "e"]).tolist()
        == np.stack([_vector("d"), _vector("e")]).astype(np.float64).tolist()
    )
    stored = cache._get_stored(next(iter(cache._vectors)))
    assert stored is not None and not stored.flags.writeable
    with pytest.raises(ValueError):
        stored[0] = 1.0


def test_the_fast_path_never_returns_a_float64_providers_reused_buffer() -> None:
    inner = _Float64Buffer()
    embedder = _caching(inner, EmbeddingVectorCache(100))
    first = embedder.embed_array(["d", "e"])  # every text a distinct miss: the fast path
    assert not np.shares_memory(first, inner.buffer)
    expected = first.copy()
    embedder.embed_array(["f", "g"])  # the provider rewrites the same buffer in place
    assert np.array_equal(first, expected)


class _Float64Buffer:
    """Array-native provider that always returns (and later rewrites) one float64 buffer."""

    array_native = True

    def __init__(self) -> None:
        self.buffer: np.ndarray = np.zeros((2, DIMS), dtype=np.float64)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return self.embed_array(texts).tolist()

    def embed_array(self, texts: list[str]) -> np.ndarray:
        for row, text in enumerate(texts):
            self.buffer[row] = _vector(text)
        return self.buffer[: len(texts)]


def test_a_failed_provider_call_stores_nothing_and_raises() -> None:
    cache = EmbeddingVectorCache(100)
    for inner in (_ArrayInner(fail_on="bad"), _ListInner(fail_on="bad")):
        embedder = _caching(inner, cache, workspace=type(inner).__name__)
        embedder.embed_texts(["ok"])
        before = list(cache._vectors)
        with pytest.raises(RuntimeError, match="provider failed"):
            if inner.array_native:
                embedder.embed_array(["new", "bad", "ok"])
            else:
                embedder.embed_texts(["new", "bad", "ok"])
        assert list(cache._vectors) == before
    with pytest.raises(TypeError):  # a malformed list value fails before anything is stored
        bad = _ListInner()
        bad.embed_texts = lambda texts: [[1.0, None]]  # type: ignore[method-assign, list-item]
        _caching(bad, cache, workspace="malformed").embed_texts(["x"])
    assert not [key for key in cache._vectors if key[1] == "malformed"]


def test_malformed_later_list_row_does_not_publish_a_valid_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = EmbeddingVectorCache(2)
    observed: list[tuple[int, int, int]] = []
    inner = _ListInner()
    embedder = _caching(inner, cache, observed=observed)
    embedder.embed_texts(["keep", "other"])
    before = dict(cache._vectors)

    def malformed(texts: list[str]) -> Any:
        assert texts == ["first", "bad"]
        return [_vector("first").tolist(), [None]]

    with monkeypatch.context() as patch:
        patch.setattr(inner, "embed_texts", malformed)
        with pytest.raises(TypeError):
            embedder.embed_texts(["keep", "first", "bad", "first"])
    # The hit still refreshes recency. Neither miss may evict an existing entry.
    assert dict(cache._vectors) == before
    assert list(cache._vectors) == list(reversed(before))
    assert observed == [(0, 2, 2)]

    texts = ["keep", "first", "bad", "first"]
    assert embedder.embed_texts(texts) == [_vector(text).tolist() for text in texts]
    assert inner.calls == [["keep", "other"], ["first", "bad"]]
    assert observed == [(0, 2, 2), (1, 2, 2)]


def test_array_and_list_paths_agree_and_share_entries() -> None:
    cache = EmbeddingVectorCache(100)
    inner = _ArrayInner()
    embedder = _caching(inner, cache)
    texts = ["p", "q", "p", "r"]
    as_array = embedder.embed_array(texts)
    assert embedder.embed_texts(texts) == as_array.tolist()
    assert len(inner.calls) == 1  # the list call was served from the array call's entries
    key = ("t", "w", "m", sha256_bytes(b"p"))
    assert cache.get(key) == _vector("p").astype(np.float64).tolist()


def test_concurrent_callers_always_get_their_own_correct_rows() -> None:
    cache = EmbeddingVectorCache(25)  # small, so threads evict each other's entries
    vocabulary = [f"v{index}" for index in range(60)]
    expected: dict[str, np.ndarray] = {
        text: _vector(text).astype(np.float64) for text in vocabulary
    }
    failures: list[str] = []

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        embedder = _caching(_ArrayInner(), cache)
        for _ in range(150):
            texts = [rng.choice(vocabulary) for _ in range(rng.randint(1, 40))]
            got = (
                embedder.embed_array(texts) if seed % 2 else np.asarray(embedder.embed_texts(texts))
            )
            if not np.array_equal(got, np.stack([expected[text] for text in texts])):
                failures.append(f"worker {seed}")
                return
            if cache.entry_count > 25:
                failures.append("bound exceeded")
                return

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    assert cache.entry_count <= 25


def test_the_bound_holds_when_one_call_exceeds_it() -> None:
    cache = EmbeddingVectorCache(10)
    inner = _ArrayInner()
    texts = [f"t{index}" for index in range(35)]
    got = _caching(inner, cache).embed_array(texts)
    assert cache.entry_count == 10
    assert got.tolist() == np.stack([_vector(text) for text in texts]).astype(np.float64).tolist()
    # every entry owns exactly one vector's bytes, nothing shared with a larger buffer
    assert {len(stored) for stored in cache._vectors.values()} == {DIMS * 8}
    assert all(type(stored) is bytes for stored in cache._vectors.values())


def test_a_width_disagreement_between_cached_and_new_vectors_is_refused() -> None:
    cache = EmbeddingVectorCache(100)
    cache.put(("t", "w", "m", sha256_bytes(b"old")), [1.0, 2.0])  # a 2-wide entry
    with pytest.raises(ValueError, match="share one dimension"):
        _caching(_ArrayInner(), cache).embed_array(["old", "new"])
