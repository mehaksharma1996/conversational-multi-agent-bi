"""SQLite exact document index: retrieval parity and store-level deterministic cases (SEC-2 S1).

Section numbers refer to ``docs/architecture/local-exact-document-index.md``. Every case uses
seeded synthetic vectors and text; nothing touches the network or a model.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.documents.chunker import DocumentChunk
from src.documents.index_types import DocumentIndexError, IndexGenerationChanged
from src.documents.sqlite_index import (
    SqliteDocumentStore,
    VectorCache,
    _digest_row,
    _digest_start,
    _Meta,
)
from src.storage import encrypted_sqlite
from tests.document_index_support import (
    MODEL,
    SCOPE,
    TAU,
    LookupEmbedder,
    check_r1,
    chunks_for,
    open_store,
    reference,
    tamper,
    unit_float32,
)


@pytest.fixture
def cache() -> VectorCache:
    return VectorCache(256)


@pytest.fixture
def index_path(tmp_path: Path) -> Path:
    return tmp_path / "docindex" / "index.sqlite3"


def _results(store: SqliteDocumentStore, query: str, top_k: int, **kwargs) -> list:
    return [(c.metadata["_id"], c.distance) for c in store.query(query, top_k=top_k, **kwargs)]


def _build(path, cache, vectors, *, filenames=None, key=None):
    """A store over ``vectors``; each chunk's metadata carries ``_id`` for result checks."""
    embedder = LookupEmbedder()
    chunks = chunks_for(vectors, embedder, filenames=filenames)
    chunks = [
        DocumentChunk(id=c.id, text=c.text, metadata={**c.metadata, "_id": c.id}) for c in chunks
    ]
    store = open_store(path, embedder, cache=cache, key=key)
    store.replace_chunks(chunks)
    ids = [c.id for c in chunks]
    return store, embedder, ids


def _clustered(rng: np.random.Generator, n: int, d: int) -> np.ndarray:
    centres = rng.standard_normal((8, d))
    return centres[rng.integers(0, 8, n)] + 0.05 * rng.standard_normal((n, d))


# --- R1 / R2 / R3 against the float64 reference ----------


@pytest.mark.parametrize("dimensions", [64, 384])
@pytest.mark.parametrize("shape", ["random", "clustered"])
def test_r1_every_query_matches_the_float64_reference(
    index_path: Path, cache: VectorCache, dimensions: int, shape: str
) -> None:
    rng = np.random.default_rng(dimensions + len(shape))
    n = 400
    stored = (
        rng.standard_normal((n, dimensions))
        if shape == "random"
        else _clustered(rng, n, dimensions)
    )
    store, embedder, ids = _build(index_path, cache, stored)
    for trial in range(25):
        query = rng.standard_normal(dimensions) if shape == "random" else stored[trial] + 0.01
        embedder.vectors[f"q{trial}"] = query
        for top_k in (1, 12, 50):
            check_r1(_results(store, f"q{trial}", top_k), reference(stored, query, ids), top_k)
    store.close()


def test_r1_rank_rule_needs_2tau_not_tau() -> None:
    """Negative control for the rule itself: τ instead of 2τ rejects a legitimate near tie."""
    ref = [("a", 0.5), ("b", 0.5 + 1.5 * TAU)]
    store_result = [("b", 0.5 + 0.7 * TAU), ("a", 0.5 + 0.8 * TAU)]  # each within τ

    check_r1(store_result, ref, 2)
    with pytest.raises(AssertionError):
        check_r1(store_result, ref, 2, rank_window=TAU)


def test_r1_checker_rejects_a_swap_outside_a_near_tie() -> None:
    ref = [("a", 0.1), ("b", 0.2)]
    with pytest.raises(AssertionError):
        check_r1([("b", 0.2), ("a", 0.1)], ref, 2)


def test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position(
    index_path: Path, cache: VectorCache
) -> None:
    rng = np.random.default_rng(7)
    n, positions = 5000, [3, 7, 1234, 2500, 4999]
    stored = rng.standard_normal((n, 32))
    for position in positions:
        stored[position] = stored[positions[0]]
    query = stored[positions[0]] + 1e-3 * rng.standard_normal(32)
    store, embedder, ids = _build(index_path, cache, stored)
    embedder.vectors["q"] = query

    result = _results(store, "q", 5)

    assert [chunk_id for chunk_id, _ in result] == [ids[p] for p in positions]
    assert len({np.float32(distance).tobytes() for _, distance in result}) == 1


def test_r2_tie_order_survives_the_streaming_path(index_path: Path) -> None:
    """The uncached (streamed, 512-row blocks) path gives the same bitwise distances and order.

    Every row is compared, at a production dimension, so a kernel whose result depends on the
    block a row is scored in (BLAS ``matmul``) fails here.
    """
    rng = np.random.default_rng(8)
    stored = rng.standard_normal((2000, 384))
    for position in (5, 511, 512, 1023, 1999):
        stored[position] = stored[5]
    store_cached, embedder, ids = _build(index_path, VectorCache(256), stored)
    embedder.vectors["q"] = stored[5] + 0.001
    cached = store_cached.query("q", top_k=2000)
    store_cached.close()
    tiny = VectorCache(32)
    tiny.reserve("blocker", tiny.ceiling_bytes)  # nothing else fits: every call streams
    streamed_store = open_store(index_path, embedder, cache=tiny)

    streamed = streamed_store.query("q", top_k=2000)

    assert tiny.stats()["admission_rejected"] >= 1
    assert [(c.metadata["_id"], c.distance) for c in streamed] == [
        (c.metadata["_id"], c.distance) for c in cached
    ]


def test_r3_repeated_queries_are_byte_identical(index_path: Path, cache: VectorCache) -> None:
    rng = np.random.default_rng(3)
    stored = rng.standard_normal((800, 64))
    store, embedder, _ = _build(index_path, cache, stored)
    embedder.vectors["q"] = rng.standard_normal(64)

    first = store.query("q", top_k=12)
    for _ in range(100):
        assert store.query("q", top_k=12) == first


def test_near_ties_follow_the_2tau_rule(index_path: Path, cache: VectorCache) -> None:
    dimensions = 8
    query = np.eye(dimensions)[0]
    gaps = [0.5 * TAU, TAU, 2 * TAU, 4 * TAU]
    stored = []
    for group, gap in enumerate(gaps):
        for distance in (0.1 * (group + 1), 0.1 * (group + 1) + gap):
            theta = math.acos(1.0 - distance)
            vector = np.zeros(dimensions)
            vector[0], vector[1] = math.cos(theta), math.sin(theta)
            stored.append(vector)
    stored_array = np.array(stored)
    store, embedder, ids = _build(index_path, cache, stored_array)
    embedder.vectors["q"] = query

    result = _results(store, "q", len(ids))
    ref = reference(stored_array, query, ids)

    check_r1(result, ref, len(ids))
    order = [chunk_id for chunk_id, _ in result]
    assert order.index(ids[6]) < order.index(ids[7]), "4τ pair must keep the reference order"


# --- deterministic store-level cases (section 7 table) ----------


def test_duplicate_vectors_with_different_ids_are_both_returned_by_position(
    index_path: Path, cache: VectorCache
) -> None:
    stored = np.array([[1.0, 0, 0], [0, 1.0, 0], [1.0, 0, 0]])
    store, embedder, ids = _build(index_path, cache, stored)
    embedder.vectors["q"] = [1.0, 0.1, 0]

    assert [chunk_id for chunk_id, _ in _results(store, "q", 2)] == [ids[0], ids[2]]


def test_zero_norm_stored_vector_scores_exactly_one(index_path: Path, cache: VectorCache) -> None:
    stored = np.array([[0.0, 0, 0], [0, 1.0, 0], [0.0, 0, 0], [-1.0, 0, 0]])
    store, embedder, ids = _build(index_path, cache, stored)
    embedder.vectors["q"] = [1.0, 0, 0]

    result = _results(store, "q", 4)

    assert [chunk_id for chunk_id, _ in result] == [ids[0], ids[1], ids[2], ids[3]]
    assert [distance for _, distance in result][:3] == [1.0, 1.0, 1.0]
    assert not any(math.isnan(distance) for _, distance in result)
    assert result[3][1] > 1.0


def test_zero_norm_query_scores_one_everywhere_and_returns_nothing_at_07(
    index_path: Path, cache: VectorCache
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(4))
    embedder.vectors["zero"] = [0.0] * 4

    assert {c.distance for c in store.query("zero", top_k=4)} == {1.0}
    assert store.query("zero", top_k=4, max_distance=0.7) == []


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_non_finite_stored_vector_fails_and_keeps_the_previous_generation(
    index_path: Path, cache: VectorCache, bad: float
) -> None:
    store, embedder, ids = _build(index_path, cache, np.eye(3))
    generation = store.current_generation()
    embedder.vectors["bad"] = [1.0, bad, 0.0]

    with pytest.raises(ValueError):
        store.replace_chunks([DocumentChunk(id="x", text="bad", metadata={})])

    assert store.current_generation() == generation and store.count() == 3


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_non_finite_query_fails_without_touching_the_cache(
    index_path: Path, cache: VectorCache, bad: float
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    embedder.vectors["bad"] = [bad, 0.0, 0.0]
    before = cache.stats()

    with pytest.raises(ValueError):
        store.query("bad", top_k=2)

    assert cache.stats() == before


def test_dimension_errors_fail_closed(index_path: Path, cache: VectorCache) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    embedder.vectors.update({"a": [1.0, 0, 0], "b": [1.0, 0], "wide": [1.0, 0, 0, 0]})

    with pytest.raises(ValueError):  # mixed dimensions in one replacement
        store.replace_chunks(
            [
                DocumentChunk(id="a", text="a", metadata={}),
                DocumentChunk(id="b", text="b", metadata={}),
            ]
        )
    with pytest.raises(DocumentIndexError) as replaced:  # a dimension other than the index's
        store.replace_chunks([DocumentChunk(id="w", text="wide", metadata={})])
    with pytest.raises(DocumentIndexError) as queried:
        store.query("wide", top_k=1)

    assert replaced.value.category == queried.value.category == "index_model_mismatch"
    assert store.count() == 3


def test_empty_index_and_blank_question(index_path: Path, cache: VectorCache) -> None:
    embedder = LookupEmbedder({"q": [1.0, 0.0]})
    store = open_store(index_path, embedder, cache=cache)

    assert store.query("q") == [] and store.lexical_search("q", 3) == [] and store.count() == 0
    assert store.query("   ") == [] and embedder.calls == 1


def test_filename_filter_is_applied_before_ranking(index_path: Path, cache: VectorCache) -> None:
    rng = np.random.default_rng(11)
    stored = rng.standard_normal((60, 16))
    filenames = ["a.pdf" if i % 5 else "b.pdf" for i in range(60)]
    store, embedder, ids = _build(index_path, cache, stored, filenames=filenames)
    query = rng.standard_normal(16)
    embedder.vectors["q"] = query
    in_b = [i for i, name in enumerate(filenames) if name == "b.pdf"]

    result = _results(store, "q", 5, where={"filename": "b.pdf"})
    check_r1(result, reference(stored, query, ids, allowed=in_b), 5)
    assert len(_results(store, "q", 50, where={"filename": "b.pdf"})) == len(in_b) == 12
    assert store.query("q", top_k=5, where={"filename": "none.pdf"}) == []
    bad_filters: list[Any] = [{"page": 1}, {"filename": 3}, {"filename": "a.pdf", "x": 1}, []]
    for bad in bad_filters:
        with pytest.raises(ValueError):
            store.query("q", top_k=5, where=bad)


def test_page_range_post_filter_sees_the_stored_metadata(
    index_path: Path, cache: VectorCache
) -> None:
    from src.documents.index_types import metadata_matches

    embedder = LookupEmbedder()
    chunks = [
        DocumentChunk(
            id=f"p{i}",
            text=f"warranty clause number {i}",
            metadata={"filename": "a.pdf", "chunk_index": i, "page_number": f"{i}-{i + 1}"},
        )
        for i in range(1, 7)
    ]
    for i, chunk in enumerate(chunks):
        embedder.vectors[chunk.text] = np.eye(6)[i]
    embedder.vectors["q"] = np.ones(6)
    store = open_store(index_path, embedder, cache=cache)
    store.replace_chunks(chunks)

    dense = store.query("q", top_k=6)
    post_filtered = {c.text for c in dense if metadata_matches(c.metadata, None, 3, 3)}

    assert {c.text: c.metadata for c in dense} == {c.text: c.metadata for c in chunks}
    assert post_filtered == {c.text for c in chunks if metadata_matches(c.metadata, None, 3, 3)}
    assert post_filtered == {"warranty clause number 2", "warranty clause number 3"}


@pytest.mark.parametrize("top_k", [0, 1, 9, 10, 11, 10**9])
def test_top_k_boundaries(index_path: Path, cache: VectorCache, top_k: int) -> None:
    rng = np.random.default_rng(5)
    stored = rng.standard_normal((10, 6))
    store, embedder, ids = _build(index_path, cache, stored)
    query = rng.standard_normal(6)
    embedder.vectors["q"] = query

    result = _results(store, "q", top_k)

    assert len(result) == min(max(top_k, 0), 10)
    if top_k:
        check_r1(result, reference(stored, query, ids), top_k)


def test_ties_straddling_the_kth_place_are_taken_in_position_order(
    index_path: Path, cache: VectorCache
) -> None:
    stored = np.array([[0, 1.0], [1.0, 0], [0, 1.0], [0, 1.0], [0, 1.0]])
    store, embedder, ids = _build(index_path, cache, stored)
    embedder.vectors["q"] = [0.2, 1.0]

    assert [chunk_id for chunk_id, _ in _results(store, "q", 3)] == [ids[0], ids[2], ids[3]]


def test_max_distance_keeps_a_chunk_exactly_at_the_threshold(
    index_path: Path, cache: VectorCache
) -> None:
    store, embedder, ids = _build(index_path, cache, np.array([[0.0, 1.0], [1.0, 0.0]]))
    embedder.vectors["q"] = [1.0, 0.0]  # ids[0] scores exactly 1.0

    kept = store.query("q", top_k=2, max_distance=1.0)
    assert [(c.metadata["_id"], c.distance) for c in kept] == [(ids[1], 0.0), (ids[0], 1.0)]
    assert [c.metadata["_id"] for c in store.query("q", top_k=2, max_distance=0.99)] == [ids[1]]


# --- isolation, generations and failed replacements ----------


def test_two_workspaces_with_the_same_pdf_stay_isolated(tmp_path: Path, cache: VectorCache) -> None:
    stored = np.eye(4)
    first, embedder_a, _ = _build(tmp_path / "a" / "index.sqlite3", cache, stored)
    second = open_store(tmp_path / "b" / "index.sqlite3", embedder_a, cache=cache, scope="t/b")
    second.replace_chunks(chunks_for(stored[:2], embedder_a))
    embedder_a.vectors["q"] = [1.0, 0, 0, 0]

    assert first.count() == 4 and second.count() == 2
    first.query("q", top_k=4)
    second.query("q", top_k=4)
    assert cache.stats()["entries"] == 2
    first.retire()
    assert second.query("q", top_k=4) and second.count() == 2


def test_scope_swapped_file_fails_closed(index_path: Path, cache: VectorCache) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    store.close()

    with pytest.raises(DocumentIndexError) as raised:
        open_store(index_path, embedder, cache=cache, scope="tenant-b/workspace-9")

    assert raised.value.category == "index_scope_mismatch"


def test_model_identity_mismatch_fails_closed(index_path: Path, cache: VectorCache) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    store.close()

    with pytest.raises(DocumentIndexError) as raised:
        open_store(index_path, embedder, cache=cache, model="another-model")

    assert raised.value.category == "index_model_mismatch"


def test_every_replacement_advances_the_generation_even_with_identical_content(
    index_path: Path, cache: VectorCache
) -> None:
    rng = np.random.default_rng(2)
    stored = rng.standard_normal((20, 8))
    store, embedder, _ = _build(index_path, cache, stored)
    first = store.current_generation()
    embedder.vectors["q"] = stored[0]
    store.query("q", top_k=3)
    store.lexical_search("c1", 3)
    lexical_key = store._lexical_cache[0] if store._lexical_cache else None

    store.replace_chunks(chunks_for(stored, embedder))

    assert store.current_generation() == first + 1
    assert store._lexical_cache is None and lexical_key is not None
    store.lexical_search("c1", 3)
    assert store._lexical_cache is not None and store._lexical_cache[0] != lexical_key
    with pytest.raises(IndexGenerationChanged):
        store.query("q", top_k=1, expected_generation=first)
    with pytest.raises(IndexGenerationChanged):
        store.lexical_search("c1", 1, expected_generation=first)
    assert store.query("q", top_k=1, expected_generation=first + 1)


def _failing_replacement(
    store: SqliteDocumentStore, embedder: LookupEmbedder, monkeypatch, fault: str
) -> None:
    import src.documents.sqlite_index as module

    new = chunks_for(np.eye(3)[::-1], embedder, prefix="new")
    if fault == "embedding":

        def explode(texts):
            raise RuntimeError("embedding backend down")

        monkeypatch.setattr(embedder, "embed_texts", explode)
    elif fault == "insert":
        new = [*new, new[0]]  # duplicate id
    elif fault == "digest":
        calls = {"n": 0}
        monkeypatch.setattr(module, "_WRITE_BLOCK_ROWS", 2)
        original = module._digest_block

        def flaky(*args):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("digest fault")
            return original(*args)

        monkeypatch.setattr(module, "_digest_block", flaky)
    elif fault == "commit":

        def refuse() -> None:
            raise RuntimeError("commit fault")

        monkeypatch.setattr(store, "_commit", refuse)
    with pytest.raises((RuntimeError, ValueError)):
        store.replace_chunks(new)
    monkeypatch.undo()


@pytest.mark.parametrize("fault", ["embedding", "insert", "digest", "commit"])
def test_failed_replacement_keeps_the_previous_generation_and_caches_nothing_new(
    index_path: Path, cache: VectorCache, monkeypatch, fault: str
) -> None:
    store, embedder, ids = _build(index_path, cache, np.eye(3))
    embedder.vectors["q"] = [1.0, 0, 0]
    generation = store.current_generation()
    store.query("q", top_k=1)

    _failing_replacement(store, embedder, monkeypatch, fault)

    assert store.current_generation() == generation
    assert store.query("q", top_k=1)[0].metadata["_id"] == ids[0]
    assert all(key[3] == generation for key in cache._entries)
    if fault == "commit":
        assert cache.stats()["invalidations"]["commit_unknown"] == 1


def test_commit_that_succeeds_but_reports_failure_serves_the_committed_generation(
    index_path: Path, cache: VectorCache, monkeypatch
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    embedder.vectors["q"] = [1.0, 0, 0]
    store.query("q", top_k=1)
    generation = store.current_generation()
    real_commit = store._commit

    def commit_then_raise() -> None:
        real_commit()
        raise OSError("connection lost after COMMIT")

    monkeypatch.setattr(store, "_commit", commit_then_raise)
    with pytest.raises(OSError):
        store.replace_chunks(chunks_for(np.eye(3)[::-1], embedder, prefix="new"))
    monkeypatch.undo()

    assert cache.stats()["entries"] == 0
    assert store.current_generation() == generation + 1
    assert store.query("q", top_k=1)[0].text.startswith("new")


def _committed_generation(path: Path, key: bytes | None) -> int:
    """The generation another connection sees: only committed state is visible to it (WAL)."""
    connection = encrypted_sqlite.connect(
        path.resolve().as_uri() + "?mode=ro", encryption_key=key, uri=True
    )
    with closing(connection):
        row = connection.execute("SELECT value FROM index_meta WHERE key = 'generation'").fetchone()
    return int(row[0])


class _PublicationWitness(VectorCache):
    """Records each publication's generation next to the generation committed at that moment."""

    def __init__(self, path: Path, key: bytes | None) -> None:
        super().__init__(256)
        self._witness_path = path
        self._witness_key = key
        self.published: list[tuple[int, int]] = []

    def publish(self, reservation, entry, *, load_ms=None):
        committed = _committed_generation(self._witness_path, self._witness_key)
        self.published.append((entry.key[3], committed))
        return super().publish(reservation, entry, load_ms=load_ms)


@pytest.mark.parametrize("key", [None, bytes.fromhex("6b" * 32)], ids=["plaintext", "keyed"])
def test_a_writer_never_publishes_an_uncommitted_generation(
    index_path: Path, monkeypatch, key: bytes | None
) -> None:
    """Contract section 7 (M19): only committed generations ever reach the cache.

    The witness reads the committed generation on an independent connection at every
    publication, across a successful replacement and a replacement whose COMMIT fails. The
    unknown-outcome drop (M9) is a second, separate defence and is not what this observes.
    """
    witness = _PublicationWitness(index_path, key)
    store, embedder, _ = _build(index_path, witness, np.eye(3), key=key)
    embedder.vectors["q"] = [1.0, 0, 0]
    store.query("q", top_k=1)

    store.replace_chunks(chunks_for(np.eye(3)[::-1], embedder, prefix="second"))
    store.query("q", top_k=1)

    def refuse() -> None:
        raise RuntimeError("commit fault")

    monkeypatch.setattr(store, "_commit", refuse)
    with pytest.raises(RuntimeError):
        store.replace_chunks(chunks_for(np.eye(3), embedder, prefix="third"))
    monkeypatch.undo()
    assert store.query("q", top_k=1)[0].text.startswith("second")

    assert len(witness.published) == 3  # one load per committed generation queried
    assert all(published == committed for published, committed in witness.published)
    assert [published for published, _ in witness.published] == [1, 2, 2]
    store.close()


# --- retirement and lifecycle ----------


def test_retirement_fails_closed_for_every_store_object(
    index_path: Path, cache: VectorCache
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    other = open_store(index_path, embedder, cache=cache)
    embedder.vectors["q"] = [1.0, 0, 0]
    other.query("q", top_k=1)

    store.retire()

    for target in (store, other):
        for call in (
            lambda s=target: s.query("q", top_k=1),
            lambda s=target: s.count(),
            lambda s=target: s.lexical_search("c0", 1),
            lambda s=target: s.replace_chunks([]),
        ):
            with pytest.raises(DocumentIndexError) as raised:
                call()
            assert raised.value.category == "index_retired"
    assert cache.stats()["entries"] == 0
    other.close()
    store.close()
    with pytest.raises(DocumentIndexError) as reopened:
        open_store(index_path, embedder, cache=VectorCache(32))
    assert reopened.value.category == "index_retired"


def test_reset_empties_the_index_and_keeps_it_usable(index_path: Path, cache: VectorCache) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    generation = store.current_generation()

    store.reset()

    assert store.count() == 0 and store.current_generation() == generation + 1
    store.replace_chunks(chunks_for(np.eye(3), embedder))
    assert store.count() == 3


def test_lock_registry_shares_one_lock_per_resolved_path(
    tmp_path: Path, cache: VectorCache
) -> None:
    embedder = LookupEmbedder()
    path = tmp_path / "x" / "index.sqlite3"
    first = open_store(path, embedder, cache=cache)
    second = open_store(tmp_path / "x" / ".." / "x" / "index.sqlite3", embedder, cache=cache)
    third = open_store(tmp_path / "y" / "index.sqlite3", embedder, cache=cache, scope="t/y")

    assert first._lock is second._lock and first._lock is not third._lock


def test_close_of_the_last_store_drops_the_path_entries(
    index_path: Path, cache: VectorCache
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    reader = open_store(index_path, embedder, cache=cache)
    embedder.vectors["q"] = [1.0, 0, 0]
    reader.query("q", top_k=1)

    store.close()
    assert cache.stats()["entries"] == 1
    reader.close()
    assert cache.stats()["entries"] == 0


def test_read_only_store_cannot_write(index_path: Path, cache: VectorCache) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    store.close()
    reader = open_store(index_path, embedder, cache=cache, read_only=True)

    with pytest.raises(PermissionError):
        reader.replace_chunks([])
    with pytest.raises(Exception, match="readonly"):
        reader._connection.execute("DELETE FROM chunks")
    assert reader.count() == 3


def test_read_only_open_of_a_missing_file_creates_nothing(
    index_path: Path, cache: VectorCache
) -> None:
    with pytest.raises(DocumentIndexError):
        open_store(index_path, LookupEmbedder(), cache=cache, read_only=True)
    assert not index_path.exists()


# --- corruption, format and digest coverage (sections 2, 6) ----------


def _closed_index(path: Path, cache: VectorCache) -> LookupEmbedder:
    store, embedder, _ = _build(path, cache, np.eye(4), filenames=["a.pdf", "a.pdf", "b.pdf", None])
    store.close()
    return embedder


@pytest.mark.parametrize(
    ("statement", "category"),
    [
        (("UPDATE chunks SET embedding = zeroblob(15) WHERE position = 1", ()), "index_unreadable"),
        (("UPDATE chunks SET embedding = zeroblob(20) WHERE position = 1", ()), "index_unreadable"),
        (("UPDATE chunks SET embedding = zeroblob(0) WHERE position = 1", ()), "index_unreadable"),
        (
            ("UPDATE index_meta SET value = 'float64' WHERE key = 'dtype'", ()),
            "index_format_unsupported",
        ),
        (
            ("UPDATE index_meta SET value = 'big' WHERE key = 'byte_order'", ()),
            "index_format_unsupported",
        ),
        (
            ("UPDATE index_meta SET value = '2' WHERE key = 'format_version'", ()),
            "index_format_unsupported",
        ),
        (("PRAGMA user_version = 9", ()), "index_format_unsupported"),
        (("UPDATE index_meta SET value = '5' WHERE key = 'chunk_count'", ()), "index_unreadable"),
        (("UPDATE index_meta SET value = '7' WHERE key = 'dimensions'", ()), "index_unreadable"),
        (("UPDATE chunks SET content = 'tampered' WHERE position = 0", ()), "index_unreadable"),
        (("UPDATE chunks SET chunk_id = 'other' WHERE position = 0", ()), "index_unreadable"),
        (
            (
                "UPDATE chunks SET filename = 'b.pdf', "
                "metadata = json_set(metadata, '$.filename', 'b.pdf') WHERE position = 0",
                (),
            ),
            "index_unreadable",
        ),
        (("UPDATE chunks SET filename = 'b.pdf' WHERE position = 0", ()), "index_unreadable"),
        (
            (
                "UPDATE chunks SET metadata = json_set(metadata, '$.page_number', 99) "
                "WHERE position = 0",
                (),
            ),
            "index_unreadable",
        ),
        (
            [
                ("UPDATE chunks SET position = 100 WHERE position = 0", ()),
                ("UPDATE chunks SET position = 0 WHERE position = 1", ()),
                ("UPDATE chunks SET position = 1 WHERE position = 100", ()),
            ],
            "index_unreadable",
        ),
        (("DELETE FROM index_meta WHERE key = 'index_id'", ()), "index_unreadable"),
    ],
)
def test_tampered_or_malformed_files_fail_closed_at_open(
    index_path: Path, cache: VectorCache, statement: tuple | list, category: str
) -> None:
    embedder = _closed_index(index_path, cache)
    tamper(index_path, *(statement if isinstance(statement, list) else [statement]))

    with pytest.raises(DocumentIndexError) as raised:
        open_store(index_path, embedder, cache=cache)

    assert raised.value.category == category


def test_non_finite_and_unnormalised_stored_vectors_fail_closed(
    index_path: Path, cache: VectorCache
) -> None:
    for blob in (np.array([np.nan, 0, 0, 0], "<f4"), np.array([2.0, 0, 0, 0], "<f4")):
        embedder = _closed_index(index_path, cache)
        tamper(
            index_path, ("UPDATE chunks SET embedding = ? WHERE position = 2", (blob.tobytes(),))
        )
        with pytest.raises(DocumentIndexError) as raised:
            open_store(index_path, embedder, cache=cache)
        assert raised.value.category == "index_unreadable"
        index_path.unlink()


def test_flipped_bytes_and_truncated_file_fail_closed(index_path: Path, cache: VectorCache) -> None:
    """Plaintext SQLite has no page checksums: a flip in unused space is harmless and invisible.

    A flipped B-tree page header is caught by ``quick_check``; a flipped byte inside stored row
    data is caught by the content digest. Keyed files detect any flip by page HMAC (encryption
    tests).
    """
    embedder = _closed_index(index_path, cache)
    data = bytes(index_path.read_bytes())
    page_size = int.from_bytes(data[16:18], "big")
    header_flip = bytearray(data)
    header_flip[page_size + 1] ^= 0xFF  # page 2's B-tree header
    row_flip = bytearray(data)
    row_flip[data.index(b"c-id-2") + 1] ^= 0x01  # inside a stored chunk id
    outcomes = []
    for corrupt in (header_flip, row_flip, data[: len(data) // 2]):
        index_path.write_bytes(bytes(corrupt))
        with pytest.raises(DocumentIndexError) as raised:
            open_store(index_path, embedder, cache=cache)
        outcomes.append(raised.value.category)

    assert outcomes == ["index_unreadable"] * 3


def test_failed_open_never_creates_overwrites_or_deletes_the_file(
    index_path: Path, cache: VectorCache
) -> None:
    embedder = _closed_index(index_path, cache)
    tamper(index_path, ("UPDATE chunks SET content = 'tampered' WHERE position = 0", ()))
    before = index_path.read_bytes()

    for _ in range(2):
        with pytest.raises(DocumentIndexError):
            open_store(index_path, embedder, cache=cache)

    assert index_path.read_bytes() == before


def test_unkeyed_digest_detects_corruption_but_is_not_authentication(
    index_path: Path, cache: VectorCache
) -> None:
    """Documents the stated boundary: whoever can rewrite a plaintext file can rewrite its digest.

    On keyed files SQLCipher's page HMAC is what resists that (see the encryption tests).
    """
    import sqlite3
    from contextlib import closing

    embedder = _closed_index(index_path, cache)
    with closing(sqlite3.connect(index_path)) as connection:
        connection.execute("UPDATE chunks SET content = 'forged' WHERE position = 0")
        raw = dict(connection.execute("SELECT key, value FROM index_meta").fetchall())
        meta = _Meta.parse(raw)
        digest = _digest_start(meta)
        for row in connection.execute(
            "SELECT position, chunk_id, filename, content, metadata, embedding FROM chunks "
            "ORDER BY position"
        ):
            _digest_row(digest, *row)
        connection.execute(
            "UPDATE index_meta SET value = ? WHERE key = 'content_digest'", (digest.hexdigest(),)
        )
        connection.commit()

    store = open_store(index_path, embedder, cache=cache)
    assert "forged" in [hit.text for hit, _ in store.lexical_search("forged", 4)]


def test_failure_messages_and_repr_carry_no_identifiers(
    index_path: Path, cache: VectorCache
) -> None:
    store, embedder, _ = _build(index_path, cache, np.eye(3))
    store.close()

    with pytest.raises(DocumentIndexError) as raised:
        open_store(index_path, embedder, cache=cache, scope="secret-tenant/secret-ws")

    text = f"{raised.value!s} {raised.value!r} {store!r}"
    for needle in ("secret-tenant", SCOPE, str(index_path), index_path.name, MODEL):
        assert needle not in text


def test_unit_float32_helper_matches_the_store_normalisation() -> None:
    from src.documents.sqlite_index import normalize_rows

    rng = np.random.default_rng(1)
    vectors = rng.standard_normal((50, 33))
    assert np.array_equal(unit_float32(vectors), normalize_rows(vectors))


# --- AI review follow-ups (S1) ----------


def test_retiring_a_closed_store_is_an_error_and_leaves_the_file_active(tmp_path: Path) -> None:
    embedder = LookupEmbedder()
    cache = VectorCache(32)
    path = tmp_path / "index.sqlite3"
    store = open_store(path, embedder, cache=cache)
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    store.close()

    with pytest.raises(RuntimeError):
        store.retire()
    assert open_store(path, embedder, cache=cache).count() == 4


def test_closed_and_retired_stores_fail_before_an_empty_answer(tmp_path: Path) -> None:
    embedder = LookupEmbedder()
    cache = VectorCache(32)
    closed = open_store(tmp_path / "closed.sqlite3", embedder, cache=cache)
    closed.close()
    retired = open_store(tmp_path / "retired.sqlite3", embedder, cache=cache)
    retired.retire()

    for call in (lambda s: s.query("   "), lambda s: s.query("q", top_k=0)):
        with pytest.raises(RuntimeError):
            call(closed)
        with pytest.raises(DocumentIndexError) as caught:
            call(retired)
        assert caught.value.category == "index_retired"
    with pytest.raises(RuntimeError):
        closed.lexical_search("  ", 3)
    with pytest.raises(DocumentIndexError):
        retired.lexical_search("  ", 3)


@pytest.mark.parametrize("streaming", [False, True], ids=["cached", "streamed"])
def test_a_row_added_behind_the_header_fails_as_unreadable(tmp_path: Path, streaming: bool) -> None:
    embedder = LookupEmbedder({"q": np.ones(4)})
    cache = VectorCache(32)
    path = tmp_path / "index.sqlite3"
    store = open_store(path, embedder, cache=cache)
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute(
            "SELECT filename, content, metadata, embedding FROM chunks WHERE position = 0"
        ).fetchone()
    tamper(
        path,
        (
            "INSERT INTO chunks (position, chunk_id, filename, content, metadata, embedding) "
            "VALUES (4, 'extra', ?, ?, ?, ?)",
            tuple(row),
        ),
    )
    blocker = cache.reserve("/blocker", cache.ceiling_bytes) if streaming else None

    with pytest.raises(DocumentIndexError) as caught:
        store.query("q", top_k=2)
    assert caught.value.category == "index_unreadable"
    if blocker is not None:
        cache.cancel(blocker)
    assert cache.bytes_in_use == 0


@pytest.mark.parametrize("keyed", [False, True], ids=["plaintext", "keyed"])
def test_a_first_open_interrupted_before_the_schema_commit_is_finished(
    tmp_path: Path, keyed: bool
) -> None:
    key = bytes.fromhex("6b" * 32) if keyed else None
    path = tmp_path / "index.sqlite3"
    connection = encrypted_sqlite.connect(path, encryption_key=key)
    try:  # what an open killed between journal_mode=WAL and the schema commit leaves behind
        assert str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower() == "wal"
    finally:
        connection.close()
    assert path.stat().st_size > 0
    embedder = LookupEmbedder()
    cache = VectorCache(32)

    with pytest.raises(DocumentIndexError) as caught:  # read-only cannot finish it
        open_store(path, embedder, cache=cache, key=key, read_only=True)
    assert caught.value.category == "index_unreadable"
    store = open_store(path, embedder, cache=cache, key=key)
    assert store.count() == 0
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    assert store.count() == 4


class _RollbackFails:
    """A store connection whose ROLLBACK fails, as after an I/O error."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    @property
    def in_transaction(self) -> bool:
        return bool(self._inner.in_transaction)

    def execute(self, sql: str, *args: Any) -> Any:
        if sql == "ROLLBACK":
            raise sqlite3.OperationalError("disk I/O error")
        return self._inner.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@pytest.mark.parametrize("failing", ["mutate", "commit"])
def test_a_failed_rollback_discards_the_connection_and_its_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    embedder = LookupEmbedder()
    cache = VectorCache(32)
    path = tmp_path / "index.sqlite3"
    store = open_store(path, embedder, cache=cache)
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    store._connection = _RollbackFails(store._connection)

    def refuse(*_: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    if failing == "commit":
        monkeypatch.setattr(store, "_commit", refuse)
    else:
        monkeypatch.setattr(store, "_write_rows", refuse)

    with pytest.raises(DocumentIndexError):
        store.replace_chunks(chunks_for(2 * np.eye(4), embedder, prefix="n"))
    with pytest.raises(DocumentIndexError) as caught:
        store.count()
    assert caught.value.category == "index_unreadable"
    other = open_store(path, embedder, cache=cache)
    assert other.count() == 4  # the failed write never committed
    other.retire()  # needs the write lock: BUSY after 5 s if the failed store still held it
