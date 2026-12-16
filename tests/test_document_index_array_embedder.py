"""SEC-2 S3: the array-native embedder-to-index interface (``ArrayTextEmbedder``).

The list path stays the reference. Every test here either proves the array path stores, digests
and ranks exactly what the list path does for the same numbers, or proves that an array the
contract does not allow is refused before storage is touched, leaving the previous generation
served.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.documents.chunker import DocumentChunk
from src.documents.embedding import (
    SentenceTransformerEmbedder,
    embedding_matrix,
    is_array_native,
)
from src.documents.embedding_cache import CachingTextEmbedder, EmbeddingVectorCache
from src.documents.index_types import DocumentIndexError
from src.documents.sqlite_index import (
    MAX_DIMENSIONS,
    VectorCache,
    _embed_arrays,
    normalize_rows,
)
from tests.document_index_support import check_r1, reference
from tests.document_index_support import open_store as _support_open

KEY = bytes.fromhex("5a" * 32)


def _open(path: Path, embedder: Any, **options: Any) -> Any:
    """``open_store`` with any embedder double (the shared helper is typed for lists)."""
    return _support_open(path, embedder, **options)


class ListEmbedder:
    """What production did before: the model's float32 array, handed over as Python floats."""

    def __init__(self, table: dict[str, np.ndarray]) -> None:
        self.table = table
        self.calls = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        rows: list[list[float]] = np.stack([self.table[text] for text in texts]).tolist()
        return rows


class ArrayEmbedder(ListEmbedder):
    """The same numbers through ``embed_array``; ``mutate_after`` scribbles on returned buffers."""

    array_native = True

    def __init__(self, table: dict[str, np.ndarray], *, view: bool = False) -> None:
        super().__init__(table)
        self.view = view
        self.returned: list[np.ndarray] = []
        self.override: Any = None

    def embed_array(self, texts: list[str]) -> Any:
        self.calls += 1
        if self.override is not None:
            return self.override(texts)
        result = np.stack([self.table[text] for text in texts])
        self.returned.append(result)
        return result


def _table(rows: int, dims: int, dtype: Any = np.float32, seed: int = 0) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed + dims)
    matrix = rng.standard_normal((rows, dims)).astype(dtype)
    matrix[rows // 2] = matrix[3]  # an exact tie across batch boundaries
    table = {f"t{index}": matrix[index] for index in range(rows)}
    for index in range(6):
        table[f"q{index}"] = (matrix[(index * 7) % rows] + 0.3 * rng.standard_normal(dims)).astype(
            dtype
        )
    return table


def _chunks(rows: int, tag: str = "") -> list[DocumentChunk]:
    return [
        DocumentChunk(
            id=f"{tag}id-{index}",
            text=f"t{index}",
            metadata={
                "filename": "doc.pdf",
                "chunk_index": index,
                "page_number": 1 + index % 5,
                "tag": tag,
            },
        )
        for index in range(rows)
    ]


def _meta(path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(path)) as connection:
        return dict(connection.execute("SELECT key, value FROM index_meta").fetchall())


def _stored(path: Path) -> list[tuple]:
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(
            "SELECT position, chunk_id, filename, content, metadata, embedding FROM chunks"
            " ORDER BY position"
        ).fetchall()


def _results(store: Any, questions: list[str], top_k: int = 15) -> list[list[tuple[int, float]]]:
    return [
        [(c.metadata["chunk_index"], c.distance) for c in store.query(q, top_k)] for q in questions
    ]


# --- equivalence ----------


@pytest.mark.parametrize("dims", [384, 1024])
@pytest.mark.parametrize("dtype", [np.float32, np.float64, np.float16])
def test_list_and_array_paths_store_digest_and_rank_identically(
    tmp_path: Path, dims: int, dtype: Any
) -> None:
    table = _table(300, dims, dtype)
    chunks = _chunks(300)
    questions = [f"q{index}" for index in range(6)]
    paths = {name: tmp_path / name / "index.sqlite3" for name in ("list", "array")}
    stores = {
        "list": _open(paths["list"], ListEmbedder(table), cache=VectorCache(64)),
        "array": _open(paths["array"], ArrayEmbedder(table), cache=VectorCache(64)),
    }
    for store in stores.values():
        store.replace_chunks(chunks, batch_size=64)
    results = {name: _results(store, questions) for name, store in stores.items()}
    assert results["array"] == results["list"]
    for store in stores.values():
        store.close()
    assert _stored(paths["array"]) == _stored(paths["list"])
    volatile = {"index_id", "created_at", "replaced_at", "content_digest"}
    list_meta, array_meta = _meta(paths["list"]), _meta(paths["array"])
    assert {k: v for k, v in array_meta.items() if k not in volatile} == {
        k: v for k, v in list_meta.items() if k not in volatile
    }
    assert array_meta["dimensions"] == str(dims)
    for name, path in paths.items():  # each digest verifies on a fresh open (contract section 6)
        reopened = _open(path, ListEmbedder(table), cache=VectorCache(64))
        assert _results(reopened, questions) == results[name]
        reopened.close()
    matrix = np.stack([table[f"t{index}"] for index in range(300)]).astype(np.float64)
    ids = [str(index) for index in range(300)]
    for question, ranked in zip(questions, results["array"], strict=True):
        named = [(str(index), distance) for index, distance in ranked]
        check_r1(named, reference(matrix, table[question].astype(np.float64), ids), 15)


def test_keyed_list_and_array_paths_answer_identically(tmp_path: Path) -> None:
    table = _table(200, 384)
    chunks = _chunks(200)
    questions = [f"q{index}" for index in range(6)]
    answers = {}
    for name, embedder in (("list", ListEmbedder(table)), ("array", ArrayEmbedder(table))):
        path = tmp_path / name / "index.sqlite3"
        store = _open(path, embedder, cache=VectorCache(64), key=KEY)
        store.replace_chunks(chunks)
        answers[name] = _results(store, questions)
        store.close()
        reopened = _open(path, embedder, cache=VectorCache(64), key=KEY)
        assert _results(reopened, questions) == answers[name]  # integrity check passes on open
        reopened.close()
        raw = (
            path.read_bytes()
        )  # long canaries: a 3-byte one occurs in 1 MB of ciphertext by chance
        assert b"doc.pdf" not in raw and b"chunk_index" not in raw
    assert answers["array"] == answers["list"]


def test_cached_and_streamed_array_results_are_bitwise_equal(tmp_path: Path) -> None:
    table = _table(1_200, 1024)
    path = tmp_path / "docindex" / "index.sqlite3"
    embedder = ArrayEmbedder(table)
    store = _open(path, embedder, cache=VectorCache(256))
    store.replace_chunks(_chunks(1_200))
    questions = [f"q{index}" for index in range(6)]
    cached = _results(store, questions, 40)
    store.close()
    tiny = VectorCache(32)
    tiny.reserve("blocker", tiny.ceiling_bytes)
    streamed = _open(path, embedder, cache=tiny)
    assert _results(streamed, questions, 40) == cached
    assert tiny.stats()["admission_rejected"] >= 1
    streamed.close()


@pytest.mark.parametrize(
    "layout",
    ["fortran", "strided", "big-endian", "read-only", "float64-view"],
)
def test_any_array_layout_gives_the_contiguous_result(tmp_path: Path, layout: str) -> None:
    table = _table(150, 384)
    chunks = _chunks(150)
    reference_store = _open(
        tmp_path / "ref" / "index.sqlite3",
        ArrayEmbedder(table),
        cache=VectorCache(32),
    )
    reference_store.replace_chunks(chunks)
    expected = _results(reference_store, ["q0", "q1"])
    embedder = ArrayEmbedder(table)

    def odd(texts: list[str]) -> np.ndarray:
        plain = np.stack([table[text] for text in texts])
        if layout == "fortran":
            return np.asfortranarray(plain)
        if layout == "strided":
            wide = np.zeros((plain.shape[0], plain.shape[1] * 2), dtype=plain.dtype)
            wide[:, ::2] = plain
            return wide[:, ::2]
        if layout == "big-endian":
            return plain.astype(">f4")
        if layout == "read-only":
            plain.setflags(write=False)
            return plain
        return np.stack([table[text] for text in texts]).astype(np.float64)[:, :]

    embedder.override = odd
    store = _open(tmp_path / layout / "index.sqlite3", embedder, cache=VectorCache(32))
    store.replace_chunks(chunks)
    assert _results(store, ["q0", "q1"]) == expected
    store.close()
    reference_store.close()


# --- ownership and mutation ----------


def test_mutating_returned_arrays_after_return_changes_nothing(tmp_path: Path) -> None:
    table = _table(260, 384)
    chunks = _chunks(260)
    control = _open(tmp_path / "c" / "index.sqlite3", ArrayEmbedder(table), cache=VectorCache(32))
    control.replace_chunks(chunks)
    expected = _results(control, ["q0", "q2"])
    control.close()

    embedder = ArrayEmbedder(table)
    shared: dict[str, Any] = {"last": None}

    def reuses_one_buffer(texts: list[str]) -> np.ndarray:
        if shared["last"] is not None:
            shared["last"][...] = (
                np.nan
            )  # the previous batch's buffer is clobbered by the next call
        result = np.stack([table[text] for text in texts])
        shared["last"] = result
        return result

    embedder.override = reuses_one_buffer
    path = tmp_path / "m" / "index.sqlite3"
    store = _open(path, embedder, cache=VectorCache(32))
    store.replace_chunks(chunks, batch_size=64)
    shared["last"][...] = 1e30
    first = _results(store, ["q0"])
    shared["last"][...] = -1.0  # the query vector's buffer, after the query
    assert first == expected[:1]
    assert _results(store, ["q0", "q2"]) == expected
    store.close()
    assert (
        _results(_open(path, ArrayEmbedder(table), cache=VectorCache(32)), ["q0", "q2"]) == expected
    )


def test_embedding_matrix_returns_an_owned_contiguous_native_copy() -> None:
    source: np.ndarray = np.arange(12, dtype=">f4").reshape(3, 4)[:, ::-1]
    source.setflags(write=False)
    embedder = MagicMock()
    embedder.embed_array.return_value = source
    owned = embedding_matrix(embedder, ["a", "b", "c"])
    assert owned.flags.c_contiguous and owned.flags.owndata and owned.flags.writeable
    assert owned.dtype == np.dtype("float32") and owned.dtype.isnative
    assert not np.shares_memory(owned, source)
    assert np.array_equal(owned, source)


@pytest.mark.parametrize(
    "dtypes",
    [
        (">f2", "<f4", ">f8", "<f2"),
        ("<f8", ">f4", "<f2", ">f8"),
        (">f4", "<f4", ">f4", "<f4"),
    ],
)
def test_direct_batch_copy_matches_owned_concatenation(dtypes: tuple[str, ...]) -> None:
    chunks = _chunks(11)
    embedder = ArrayEmbedder({})
    expected: list[np.ndarray] = []
    sources: list[np.ndarray] = []

    def provide(texts: list[str]) -> np.ndarray:
        if sources:
            sources[-1].fill(np.nan)
        dtype = dtypes[len(sources)]
        values: np.ndarray = np.arange(8 * len(texts), dtype=np.float64).reshape(-1, 8)
        source = ((values + len(sources)) / 7).astype(dtype)
        sources.append(source)
        view = source[:, ::-2]
        view.setflags(write=False)
        expected.append(np.array(view, dtype=view.dtype.newbyteorder("="), order="C"))
        return view

    embedder.override = provide
    result = _embed_arrays(embedder, chunks, 3)
    sources[-1].fill(np.nan)
    reference_matrix = normalize_rows(np.concatenate(expected))
    assert embedder.calls == 4
    assert result.dtype == np.dtype("<f4")
    assert result.shape == (11, 4)
    assert result.flags.owndata and result.flags.c_contiguous and result.flags.writeable
    assert result.tobytes() == reference_matrix.tobytes()


def test_fixed_width_writer_uses_one_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = _chunks(65)
    source: np.ndarray = np.arange(64 * 384, dtype=np.float64).reshape(64, 384)
    embedder = ArrayEmbedder({})
    embedder.override = lambda texts: source[: len(texts)]
    allocations: list[int] = []
    allocate = np.empty

    def measured(*args: Any, **kwargs: Any) -> np.ndarray:
        result = allocate(*args, **kwargs)
        allocations.append(result.nbytes)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(np, "empty", measured)
        patch.setattr(np, "concatenate", MagicMock(side_effect=AssertionError("second matrix")))
        result = _embed_arrays(embedder, chunks, 64)
    # One float32 destination: the full float64 matrix is never allocated (SEC-2 P9).
    assert allocations == [65 * 384 * 4]
    assert not np.shares_memory(result, source)
    expected = normalize_rows(np.concatenate([source, source[:1]]))
    assert result.tobytes() == expected.tobytes()


@pytest.mark.parametrize("dims", [1, 7, 33, 384, 1024])
@pytest.mark.parametrize("batch_size", [1, 3, 64, 1000])
def test_fused_normalisation_is_bitwise_identical_to_normalize_rows(
    dims: int, batch_size: int
) -> None:
    rng = np.random.default_rng(dims * 1000 + batch_size)
    matrix = rng.standard_normal((131, dims)) * rng.uniform(1e-3, 1e3, size=(131, 1))
    matrix[5] = 0.0
    matrix[17] = matrix[16]
    dtypes = ["<f8", ">f4", "<f2", ">f8"]
    embedder = ArrayEmbedder({})
    blocks: list[np.ndarray] = []

    def provide(texts: list[str]) -> np.ndarray:
        start = sum(len(block) for block in blocks)
        block = matrix[start : start + len(texts)].astype(dtypes[len(blocks) % len(dtypes)])
        blocks.append(block)
        return block

    embedder.override = provide
    result = _embed_arrays(embedder, _chunks(131), batch_size)
    widened = np.concatenate([block.astype(np.float64) for block in blocks])
    assert result.tobytes() == normalize_rows(widened).tobytes()
    assert not result[5].any()


def test_non_finite_is_reported_only_after_later_errors() -> None:
    chunks = _chunks(6)
    embedder = ArrayEmbedder({})
    batches = iter([np.full((2, 8), np.nan), np.ones((2, 8)), np.ones((3, 8))])
    embedder.override = lambda texts: next(batches)
    with pytest.raises(ValueError, match="count did not match"):
        _embed_arrays(embedder, chunks, 2)
    batches = iter([np.full((2, 8), np.inf), np.ones((2, 8)), np.ones((2, 9))])
    with pytest.raises(ValueError, match="share one dimension"):
        _embed_arrays(embedder, chunks, 2)
    batches = iter([np.ones((2, 8)), np.ones((2, 8)), np.array([[1.0] * 8, [np.nan] * 8])])
    with pytest.raises(ValueError, match="finite"):
        _embed_arrays(embedder, chunks, 2)


def test_later_count_error_precedes_width_error(tmp_path: Path) -> None:
    store, embedder, before = _established(tmp_path)
    generation = store.current_generation()
    batches = iter([np.ones((2, 32)), np.ones((2, 1)), np.ones((2, 32))])
    embedder.override = lambda texts: next(batches)
    with pytest.raises(
        ValueError, match="Embedding count did not match the number of document chunks"
    ):
        store.replace_chunks(_chunks(5), batch_size=2)
    embedder.override = None
    assert store.current_generation() == generation
    assert _results(store, ["q0"]) == before
    store.close()


# --- refusals ----------


def _established(tmp_path: Path, dims: int = 32) -> tuple[Any, ArrayEmbedder, list]:
    table = _table(100, dims)
    embedder = ArrayEmbedder(table)
    store = _open(tmp_path / "e" / "index.sqlite3", embedder, cache=VectorCache(32))
    store.replace_chunks(_chunks(100))
    return store, embedder, _results(store, ["q0"])


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (lambda n, d: np.ones((n, d), dtype=np.int64), "float16, float32 or float64"),
        (lambda n, d: np.ones((n, d), dtype=np.complex128), "float16, float32 or float64"),
        (lambda n, d: np.ones((n, d), dtype=bool), "float16, float32 or float64"),
        (lambda n, d: np.ones((n, d), dtype=object), "float16, float32 or float64"),
        (lambda n, d: np.ones((n, d), dtype=np.longdouble), None),
        (lambda n, d: np.ones((n, d)).tolist(), "must return a NumPy array"),
        (lambda n, d: np.ma.masked_array(np.ones((n, d))), "must return a NumPy array"),
        (lambda n, d: np.ones(n * d), "two-dimensional"),
        (lambda n, d: np.ones((n, d, 1)), "two-dimensional"),
        (lambda n, d: np.ones((n + 1, d)), "count did not match the number of document chunks"),
        (lambda n, d: np.ones((n, 0)), "dimension is out of range"),
        (lambda n, d: np.full((n, d), np.nan), "finite"),
        (lambda n, d: np.full((n, d), np.inf, dtype=np.float32), "finite"),
        (lambda n, d: np.ones((n, MAX_DIMENSIONS + 1), dtype=np.float32), "out of range"),
    ],
)
def test_invalid_arrays_are_refused_and_the_previous_index_stays_served(
    tmp_path: Path, bad: Any, message: str | None
) -> None:
    store, embedder, before = _established(tmp_path)
    generation = store.current_generation()
    embedder.override = lambda texts: bad(len(texts), 32)
    if message is None and np.dtype(np.longdouble).itemsize == 8:
        pytest.skip("longdouble is float64 on this platform, so it is a valid input here")
    with pytest.raises(ValueError, match=message or "float16, float32 or float64"):
        store.replace_chunks(_chunks(100, "new-"))
    embedder.override = None
    assert store.current_generation() == generation
    assert _results(store, ["q0"]) == before
    store.close()


def test_a_dimension_change_is_a_model_mismatch_on_the_array_path(tmp_path: Path) -> None:
    store, embedder, before = _established(tmp_path, dims=32)
    embedder.override = lambda texts: np.ones((len(texts), 48), dtype=np.float32)
    with pytest.raises(DocumentIndexError) as raised:
        store.replace_chunks(_chunks(100, "new-"))
    assert raised.value.category == "index_model_mismatch"
    embedder.override = None
    assert _results(store, ["q0"]) == before
    store.close()


def test_widths_must_agree_across_batches(tmp_path: Path) -> None:
    store, embedder, before = _established(tmp_path)
    calls = {"n": 0}

    def drifting(texts: list[str]) -> np.ndarray:
        calls["n"] += 1
        return np.ones((len(texts), 32 if calls["n"] == 1 else 31), dtype=np.float32)

    embedder.override = drifting
    with pytest.raises(ValueError, match="share one dimension"):
        store.replace_chunks(_chunks(100, "new-"), batch_size=40)
    embedder.override = None
    assert _results(store, ["q0"]) == before
    store.close()


def test_a_failing_second_batch_leaves_the_previous_generation(tmp_path: Path) -> None:
    store, embedder, before = _established(tmp_path)
    generation = store.current_generation()
    calls = {"n": 0}

    def fails_later(texts: list[str]) -> np.ndarray:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("model crashed")
        return np.stack([embedder.table[t.removeprefix("new-")] for t in texts])

    embedder.override = fails_later
    with pytest.raises(RuntimeError, match="model crashed"):
        store.replace_chunks(_chunks(100), batch_size=40)
    embedder.override = None
    assert store.current_generation() == generation
    assert _results(store, ["q0"]) == before
    store.replace_chunks(_chunks(100, "next-"))
    assert store.current_generation() == generation + 1
    store.close()


def test_query_vectors_are_validated_on_the_array_path(tmp_path: Path) -> None:
    store, embedder, _ = _established(tmp_path)
    embedder.override = lambda texts: np.ones((2, 32), dtype=np.float32)
    with pytest.raises(ValueError, match="exactly one query vector"):
        store.query("q0")
    embedder.override = lambda texts: np.full((1, 32), np.nan, dtype=np.float32)
    with pytest.raises(ValueError, match="finite"):
        store.query("q0")
    store.close()


# --- opt-in rule ----------


def test_only_a_literal_true_opts_in() -> None:
    assert not is_array_native(MagicMock())
    assert not is_array_native(ListEmbedder({}))
    truthy = ArrayEmbedder({})
    truthy.array_native = 1  # type: ignore[assignment]
    assert not is_array_native(truthy)
    assert is_array_native(ArrayEmbedder({}))


def test_a_mock_embedder_stays_on_the_list_path(tmp_path: Path) -> None:
    table = _table(20, 16)
    embedder = MagicMock()
    embedder.embed_texts.side_effect = lambda texts: [table[t].tolist() for t in texts]
    store = _open(tmp_path / "x" / "index.sqlite3", embedder, cache=VectorCache(32))
    store.replace_chunks(_chunks(20))
    assert store.count() == 20
    embedder.embed_array.assert_not_called()
    store.close()


# --- concurrency ----------


def test_concurrent_array_replacements_never_mix_generations(tmp_path: Path) -> None:
    table = _table(300, 64)
    embedder = ArrayEmbedder(table)
    path = tmp_path / "docindex" / "index.sqlite3"
    cache = VectorCache(64)
    writer = _open(path, embedder, cache=cache)
    reader = _open(path, embedder, cache=cache)
    generations = [_chunks(300, "a-"), _chunks(300, "b-")]
    writer.replace_chunks(generations[0])
    stop = threading.Event()
    problems: list[str] = []
    seen_generations: set[int] = set()

    def read() -> None:
        while not stop.is_set():
            try:
                generation = reader.current_generation()
                rows = reader.query("q1", top_k=12, expected_generation=generation)
            except DocumentIndexError as exc:
                problems.append(exc.category)
                return
            except Exception as exc:  # IndexGenerationChanged is the allowed outcome
                if type(exc).__name__ != "IndexGenerationChanged":
                    problems.append(repr(exc))
                    return
                continue
            seen_generations.add(generation)
            if len({c.metadata["tag"] for c in rows}) > 1:
                problems.append("mixed")

    threads = [threading.Thread(target=read) for _ in range(6)]
    for thread in threads:
        thread.start()
    for round_ in range(10):
        writer.replace_chunks(generations[round_ % 2])
    stop.set()
    for thread in threads:
        thread.join(10)
    assert problems == []
    assert writer.current_generation() == 11
    writer.close()
    reader.close()


# --- caching decorator ----------


def _caching(inner: Any, cache: EmbeddingVectorCache | None = None) -> CachingTextEmbedder:
    return CachingTextEmbedder(
        inner,
        cache or EmbeddingVectorCache(100),
        tenant_id="t",
        workspace_id="w",
        model_identity="m",
    )


def test_the_caching_decorator_is_array_native_only_when_its_inner_embedder_is() -> None:
    table = _table(10, 8)
    assert not is_array_native(_caching(ListEmbedder(table)))
    assert is_array_native(_caching(ArrayEmbedder(table)))
    with pytest.raises(TypeError):
        _caching(ListEmbedder(table)).embed_array(["t1"])


def test_cached_arrays_equal_lists_and_cannot_be_changed_by_callers() -> None:
    table = _table(10, 8)
    vectors = EmbeddingVectorCache(100)
    embedder = _caching(ArrayEmbedder(table), vectors)
    texts = ["t1", "t2", "t1", "t3"]
    first = embedder.embed_array(texts)
    assert first.dtype == np.float64 and first.flags.c_contiguous
    assert first.tolist() == embedder.embed_texts(texts)
    assert first.tolist() == ListEmbedder(table).embed_texts(texts)
    first[...] = np.nan  # the caller owns its result
    assert embedder.embed_array(texts).tolist() == ListEmbedder(table).embed_texts(texts)
    stored = vectors._get_stored(("t", "w", "m", next(iter(vectors._vectors))[3]))
    assert stored is not None and not stored.flags.writeable
    listed = embedder.embed_texts(["t1"])
    listed[0][0] = 99.0
    assert embedder.embed_texts(["t1"])[0][0] == float(table["t1"][0])


def test_the_list_path_through_the_cache_is_unchanged() -> None:
    table = _table(10, 8)
    inner = ListEmbedder(table)
    embedder = _caching(inner)
    assert embedder.embed_texts(["t1", "t2"]) == inner.embed_texts(["t1", "t2"])
    assert embedder.embed_texts(["t1", "t2"]) == inner.embed_texts(["t1", "t2"])
    assert inner.calls == 3  # second decorator call was all hits
    with pytest.raises(TypeError):  # nested lists fail in ``float`` exactly as before SEC-2 S3
        EmbeddingVectorCache(1).put(("a", "b", "c", "d"), [[1.0]])
    with pytest.raises(ValueError, match="one-dimensional"):
        EmbeddingVectorCache(1).put(("a", "b", "c", "d"), np.ones((1, 2)))


def test_index_through_the_cached_array_path_matches_the_list_path(tmp_path: Path) -> None:
    table = _table(200, 384)
    chunks = _chunks(200)
    answers: list[Any] = []
    for embedder in (_caching(ListEmbedder(table)), _caching(ArrayEmbedder(table))):
        path = tmp_path / str(len(answers)) / "index.sqlite3"
        store = _open(path, embedder, cache=VectorCache(64))
        store.replace_chunks(chunks)
        store.replace_chunks(chunks)  # second replacement is served from the embedding cache
        answers.append((_results(store, ["q0", "q3"]), store.current_generation()))
        store.close()
        answers.append(_stored(path))
    assert answers[0] == answers[2] and answers[1] == answers[3]


# --- production embedder and list-only backends ----------


class _FakeModel:
    def encode(self, texts: list[str], convert_to_numpy: bool) -> np.ndarray:
        assert convert_to_numpy
        rng = np.random.default_rng(len(texts))
        return rng.standard_normal((len(texts), 384)).astype(np.float32)


def test_sentence_transformer_embedder_lists_equal_its_arrays() -> None:
    embedder = SentenceTransformerEmbedder("some-local-model")
    embedder._model = _FakeModel()  # type: ignore[assignment]
    assert is_array_native(embedder)
    array = embedder.embed_array(["a", "b"])
    assert array.dtype == np.float32 and array.shape == (2, 384)
    assert embedder.embed_texts(["a", "b"]) == array.tolist()
    assert embedder.embed_texts([]) == []
    assert embedder.embed_array([]).shape == (0, 0)


def test_chroma_keeps_using_lists_from_an_array_native_embedder(tmp_path: Path) -> None:
    pytest.importorskip("chromadb")
    from src.documents.vector_store import ChromaDocumentStore

    table = _table(30, 16)
    embedder = ArrayEmbedder(table)
    store = ChromaDocumentStore(persist_dir=tmp_path / "chroma", embedder=embedder)
    store.add_chunks(_chunks(30))
    assert embedder.returned == []  # only embed_texts was used
    found = store.query("q0", top_k=3)
    assert len(found) == 3


def test_the_production_composition_never_converts_through_lists(tmp_path: Path) -> None:
    """API default: SentenceTransformerEmbedder behind CachingTextEmbedder into the sqlite index."""
    model = SentenceTransformerEmbedder("some-local-model")
    model._model = _FakeModel()  # type: ignore[assignment]

    def forbidden(texts: list[str]) -> list[list[float]]:
        raise AssertionError("the sqlite index must not call embed_texts on this path")

    model.embed_texts = forbidden  # type: ignore[method-assign]
    for embedder in (model, _caching(model)):
        assert is_array_native(embedder)
        store = _open(
            tmp_path / str(id(embedder)) / "index.sqlite3", embedder, cache=VectorCache(32)
        )
        store.replace_chunks(_chunks(130), batch_size=64)
        assert len(store.query("t5", top_k=3)) == 3
        store.close()


def test_the_cache_still_refuses_non_numeric_list_values() -> None:
    """Review finding: NumPy would turn None into NaN; the list path keeps ``float`` semantics."""
    with pytest.raises(TypeError):
        EmbeddingVectorCache(1).put(("a", "b", "c", "d"), [None, 1.0])
    inner = MagicMock()
    inner.embed_texts.return_value = [[None, 1.0]]
    with pytest.raises(TypeError):
        _caching(inner).embed_texts(["t"])


def test_a_short_inner_array_reports_the_providers_count_message() -> None:
    inner = ArrayEmbedder(_table(4, 8))
    inner.override = lambda texts: np.ones((len(texts) + 1, 8), dtype=np.float32)
    with pytest.raises(ValueError, match="unexpected vector count"):
        _caching(inner).embed_array(["t1", "t2"])
