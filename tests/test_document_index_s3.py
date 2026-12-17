"""SEC-2 S3: the performance changes keep every S1/S2 guarantee (contract sections 3, 5 and 7).

- Selection is the full stable sort (ties included); the S3 partition variant was reverted (P13).
- The ``vecdot`` kernel keeps cached and streamed results bitwise equal at 1,024-d and stays within
  τ of the float64 reference (R1); identical rows tie bitwise (R2).
- Scoring outside the file lock never mixes generations: a replacement or retirement that lands
  while a query scores is detected before rows are fetched.
- The column-wise block validator accepts and rejects exactly what the S1 per-row validator did,
  and the reader and writer both match the original per-row framing.
- A benchmark child's peak memory excludes its parent's high-water mark (Linux, P9 and P12).

Offline, seeded and deterministic.
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import src.documents.sqlite_index as module
from scripts.offline_execution import run_offline_python
from src.documents.chunker import DocumentChunk
from src.documents.index_types import DocumentIndexError, IndexGenerationChanged
from src.documents.sqlite_index import VectorCache, _select, canonical_metadata
from tests.document_index_support import (
    LookupEmbedder,
    check_r1,
    chunks_for,
    open_store,
    reference,
)


def _build(path: Path, cache: VectorCache, vectors: np.ndarray, tag: str = "") -> tuple:
    embedder = LookupEmbedder()
    chunks = [
        DocumentChunk(
            id=f"{tag}{c.id}", text=f"{tag}{c.text}", metadata={**c.metadata, "_id": c.id}
        )
        for c in chunks_for(vectors, embedder)
    ]
    for chunk, vector in zip(chunks, vectors, strict=True):
        embedder.vectors[chunk.text] = list(vector)
    store = open_store(path, embedder, cache=cache)
    store.replace_chunks(chunks)
    return store, embedder, [c.metadata["_id"] for c in chunks], chunks


# --- selection (pinned to the full stable sort) ----------


def _full_sort_prefix(positions: np.ndarray, distances: np.ndarray, top_k: int) -> tuple:
    order = np.argsort(distances, kind="stable")[:top_k]
    return positions[order], distances[order]


@pytest.mark.parametrize("seed", range(6))
def test_selection_equals_the_full_stable_sort(seed: int) -> None:
    rng = np.random.default_rng(seed)
    count = int(rng.integers(1, 400))
    # Few distinct values: ties everywhere, including across the k-th place.
    distances = rng.integers(0, 7, count).astype(np.float32) / np.float32(7)
    positions = np.sort(rng.choice(10_000, count, replace=False)).astype(np.int64)
    for top_k in sorted({1, 2, 3, count - 1, count, count + 1, *rng.integers(1, count + 2, 20)}):
        if top_k < 1:
            continue
        got_positions, got_distances = _select(positions, distances, int(top_k))
        want_positions, want_distances = _full_sort_prefix(positions, distances, int(top_k))
        assert np.array_equal(got_positions, want_positions)
        assert np.array_equal(got_distances, want_distances)


@pytest.mark.parametrize("width", [1, 384, 1024, module.MAX_DIMENSIONS])
@pytest.mark.parametrize("dtype", ["<f2", ">f4", "<f8"])
def test_normalization_matches_previous_bytes(width: int, dtype: str) -> None:
    rng = np.random.default_rng(20261213 + width)
    source = rng.standard_normal((17, width * 2)).astype(dtype)
    view = source[:, ::-2]
    view[0] = 0.0
    view[1] = -0.0
    view[2] = np.finfo(dtype).tiny
    view[3] = 0.0
    view[3, 0] = -1.0
    view.setflags(write=False)
    before = source.tobytes()
    # Exact pre-optimization expression, including float64 division before the cast.
    matrix = np.asarray(view, dtype=np.float64)
    norms = np.sqrt(np.einsum("ij,ij->i", matrix, matrix))
    safe = np.where(norms > 0.0, norms, 1.0)
    reference_bytes = (matrix / safe[:, None]).astype("<f4").tobytes()
    result = module.normalize_rows(view)
    assert result.shape == view.shape and result.dtype == np.dtype("<f4")
    assert result.flags.owndata and result.flags.c_contiguous
    assert result.tobytes() == reference_bytes
    assert source.tobytes() == before


def test_normalization_preserves_float64_range_until_the_final_cast() -> None:
    # Both inputs are finite and their squared norms fit in float64. Premature
    # conversion to float32 would make one norm infinite and the other zero.
    rows = [[3e100, -4e100], [3e-100, -4e-100]]
    expected = np.array([[0.6, -0.8], [0.6, -0.8]], dtype="<f4")
    assert module.normalize_rows(rows).tobytes() == expected.tobytes()


# --- kernel: R1, R2 and the streamed path at 1,024-d ----------


def test_r1_and_streamed_equality_at_1024_dimensions(tmp_path: Path) -> None:
    rng = np.random.default_rng(1024)
    stored = rng.standard_normal((1_500, 1_024))
    for position in (3, 511, 512, 1_234, 1_499):  # R2 duplicates across block boundaries
        stored[position] = stored[3]
    path = tmp_path / "docindex" / "index.sqlite3"
    store, embedder, ids, _ = _build(path, VectorCache(256), stored)
    queries = {
        f"q{trial}": stored[(trial * 97) % 1_500] + 0.3 * rng.standard_normal(1_024)
        for trial in range(12)
    }
    queries["tie"] = stored[3] + 0.001
    embedder.vectors.update({name: list(vector) for name, vector in queries.items()})
    cached = {name: store.query(name, top_k=40) for name in queries}
    store.close()
    tiny = VectorCache(32)
    tiny.reserve("blocker", tiny.ceiling_bytes)  # every call streams 512-row blocks
    streamed_store = open_store(path, embedder, cache=tiny)

    for name, vector in queries.items():
        streamed = streamed_store.query(name, top_k=40)
        assert [(c.metadata["_id"], c.distance) for c in streamed] == [
            (c.metadata["_id"], c.distance) for c in cached[name]
        ]
        check_r1(
            [(c.metadata["_id"], c.distance) for c in cached[name]],
            reference(stored, vector, ids),
            40,
        )
    ties = [
        c
        for c in cached["tie"]
        if c.metadata["_id"] in {ids[p] for p in (3, 511, 512, 1_234, 1_499)}
    ]
    assert len({c.distance for c in ties}) == 1
    assert [c.metadata["_id"] for c in ties] == [ids[p] for p in (3, 511, 512, 1_234, 1_499)]
    assert tiny.stats()["admission_rejected"] >= 1
    streamed_store.close()


# --- scoring outside the file lock ----------


def _two_generations(tmp_path: Path) -> tuple:
    rng = np.random.default_rng(5)
    first = rng.standard_normal((300, 32))
    second = rng.standard_normal((300, 32))
    path = tmp_path / "docindex" / "index.sqlite3"
    cache = VectorCache(64)
    store, embedder, _, _ = _build(path, cache, first, tag="g1-")
    embedder.vectors["q"] = list(first[7])
    second_chunks = [
        DocumentChunk(
            id=f"g2-{c.id}", text=f"g2-{c.text}", metadata={**c.metadata, "_id": f"g2-{c.id}"}
        )
        for c in chunks_for(second, embedder)
    ]
    for chunk, vector in zip(second_chunks, second, strict=True):
        embedder.vectors[chunk.text] = list(vector)
    writer = open_store(path, embedder, cache=cache)
    return store, writer, second_chunks


def test_a_replacement_while_scoring_is_redone_on_one_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, writer, second_chunks = _two_generations(tmp_path)
    original = module.score_rows
    landed: list[bool] = []

    def score_then_replace(rows: Any, query: Any) -> Any:
        if not landed:
            landed.append(True)
            writer.replace_chunks(second_chunks)  # the file lock is free while scoring
        return original(rows, query)

    monkeypatch.setattr(module, "score_rows", score_then_replace)
    result = store.query("q", top_k=20)

    assert landed
    generations = {chunk.text.split("-", 1)[0] for chunk in result}
    assert generations == {"g2"}, "the stale ranking must not be paired with new rows"
    # Fetching old positions from the new file also yields only g2 labels. Check
    # the ranking and distances against a fresh query on the committed replacement.
    expected = writer.query("q", top_k=20)
    assert [(c.metadata["_id"], c.distance) for c in result] == [
        (c.metadata["_id"], c.distance) for c in expected
    ]


def test_a_replacement_while_scoring_raises_for_a_pinned_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, writer, second_chunks = _two_generations(tmp_path)
    generation = store.current_generation()
    original = module.score_rows

    def score_then_replace(rows: Any, query: Any) -> Any:
        writer.replace_chunks(second_chunks)
        return original(rows, query)

    monkeypatch.setattr(module, "score_rows", score_then_replace)
    with pytest.raises(IndexGenerationChanged):
        store.query("q", top_k=20, expected_generation=generation)


def test_a_retirement_while_scoring_fails_as_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, writer, _ = _two_generations(tmp_path)
    original = module.score_rows

    def score_then_retire(rows: Any, query: Any) -> Any:
        writer.retire()
        return original(rows, query)

    monkeypatch.setattr(module, "score_rows", score_then_retire)
    with pytest.raises(DocumentIndexError) as raised:
        store.query("q", top_k=20)
    assert raised.value.category == "index_retired"


def test_queries_on_one_index_score_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While one query is inside scoring, another query on the same file completes (P8)."""
    store, _, _ = _two_generations(tmp_path)
    store.query("q", top_k=5)  # load the cache entry
    original = module.score_rows
    inside, release = threading.Event(), threading.Event()

    def blocking_score(rows: Any, query: Any) -> Any:
        if threading.current_thread().name == "first":
            inside.set()
            release.wait(30)
        return original(rows, query)

    monkeypatch.setattr(module, "score_rows", blocking_score)
    answers: list[int] = []
    first = threading.Thread(target=lambda: store.query("q", top_k=5), name="first")
    second = threading.Thread(target=lambda: answers.append(len(store.query("q", top_k=5))))
    first.start()
    assert inside.wait(10)
    second.start()
    second.join(5)
    completed_while_first_scored = not second.is_alive()
    release.set()
    first.join(10)
    second.join(10)
    # Checked in this thread: the second query finished while the first was still scoring, which
    # is impossible if scoring held the file lock.
    assert completed_while_first_scored
    assert answers == [5]


def test_concurrent_queries_and_replacements_never_mix_generations(tmp_path: Path) -> None:
    store, writer, second_chunks = _two_generations(tmp_path)
    first_chunks = [
        DocumentChunk(
            id=c.id.replace("g2-", "g1-"),
            text=c.text.replace("g2-", "g1-", 1),
            metadata={**c.metadata, "_id": c.id.replace("g2-", "g1-")},
        )
        for c in second_chunks
    ]
    for chunk, twin in zip(first_chunks, second_chunks, strict=True):
        writer.embedder.vectors[chunk.text] = writer.embedder.vectors[twin.text]
    stop = threading.Event()
    problems: list[str] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                result = store.query("q", top_k=12)
            except DocumentIndexError as exc:
                problems.append(exc.category)
                return
            if len({chunk.text.split("-", 1)[0] for chunk in result}) > 1:
                problems.append("mixed")
                return

    threads = [threading.Thread(target=reader) for _ in range(6)]
    for thread in threads:
        thread.start()
    for round_ in range(12):
        writer.replace_chunks(second_chunks if round_ % 2 == 0 else first_chunks)
    stop.set()
    for thread in threads:
        thread.join(10)
    assert problems == []


# --- writer equivalence ----------


@pytest.mark.parametrize("optional", [False, True])
def test_writer_metadata_bytes(optional: bool) -> None:
    records: list[dict[str, Any]] = [
        {},
        {"z": '},\n{}\r{\x00\\"\t\u2028', "a": "雪😀", "filename": ""},
        {"page_number": 3, "filename": "é.pdf", "flag": True},
        {"filename": "é.pdf", "page_number": 3, "flag": True},
        {"filename": None, "\r\n": "},[{"},
    ]
    if optional:
        records.append({"value": -0.0})
    actual = list(module._metadata_block(records))
    assert list(map(str.encode, actual)) == [canonical_metadata(r).encode() for r in records]
    assert actual[2] == actual[3]


@pytest.mark.parametrize("bad", [{1: 3}, {"bad": []}, {"x": float("nan")}, {"x": float("inf")}])
def test_writer_rejects_invalid_metadata(bad: Any) -> None:
    with pytest.raises(ValueError) as original:
        canonical_metadata(bad)
    with pytest.raises(ValueError) as batched:
        list(module._metadata_block([{}, bad]))
    assert str(batched.value) == str(original.value)


@pytest.mark.parametrize("key", [None, bytes.fromhex("4c" * 32)], ids=["plain", "keyed"])
def test_writer_blocks_match_scalar_digest_and_reject_tampering(
    tmp_path: Path, key: bytes | None
) -> None:
    path = tmp_path / "docindex" / "index.sqlite3"
    embedder = LookupEmbedder({"q": [1, 0, 0]})
    cache = VectorCache(32)
    store = open_store(path, embedder, cache=cache, key=key)
    count = 2 * module._WRITE_BLOCK_ROWS + 1
    chunks = chunks_for(np.tile([1, 0, 0], (count, 1)), embedder)
    chunks[-1] = DocumentChunk("雪", "é\n😀", {"page_number": 5, "filename": "}\r{.pdf"})
    embedder.vectors[chunks[-1].text] = [0, 1, 0]
    store.replace_chunks(chunks)
    conn = store._connection
    meta = store._read_meta(conn)
    rows = conn.execute(module._SELECT_ROWS).fetchall()
    assert len(rows) == count
    original = module._digest_start(meta)
    for i, (chunk, row) in enumerate(zip(chunks, rows, strict=True)):
        blob = np.asarray(embedder.vectors[chunk.text], dtype="<f4").tobytes()
        expected: tuple[Any, ...] = (
            i,
            chunk.id,
            chunk.metadata["filename"],
            chunk.text,
            canonical_metadata(chunk.metadata),
            blob,
        )
        assert row == expected
        module._digest_row(original, *expected)
    assert original.hexdigest() == meta.content_digest
    # Hold the header fixed so generation changes cannot hide a missing field.
    for column, replacement in enumerate(
        (
            count,
            "other",
            "",
            "changed",
            canonical_metadata({**chunks[-1].metadata, "page_number": 6}),
            rows[0][-1],
        )
    ):
        changed = list(rows[-1])
        changed[column] = replacement
        probe = module._digest_start(meta)
        positions, ids, names, texts, metadata, vectors = zip(*rows[:-1], changed, strict=True)
        module._digest_block(probe, positions, ids, names, texts, metadata, vectors, 12)
        assert probe.hexdigest() != meta.content_digest
    cached = store.query("q", top_k=3)
    assert cache.stats()["entries"] == 1
    assert 0 < cache.stats()["bytes_in_use"] <= cache.ceiling_bytes
    store.close()
    blocked = VectorCache(32)
    assert blocked.reserve("blocker", blocked.ceiling_bytes) is not None
    store = open_store(path, embedder, cache=blocked, key=key)
    assert store.query("q", top_k=3) == cached
    assert blocked.stats()["admission_rejected"] >= 1
    assert blocked.stats()["peak_bytes"] == blocked.ceiling_bytes
    # Valid JSON, matching filename, only the page changed.
    store._connection.execute(
        "UPDATE chunks SET metadata = ? WHERE position = ?",
        (canonical_metadata({**chunks[-1].metadata, "page_number": 6}), count - 1),
    )
    store._connection.commit()
    store.close()
    with pytest.raises(DocumentIndexError) as exc:
        open_store(path, embedder, cache=VectorCache(32), key=key)
    assert exc.value.category == "index_unreadable"


# --- column-wise block validation ----------


def _reference_validate(rows: list[tuple], start: int, width: int, dimensions: int, digest: Any):
    """The S1 per-row validator, kept here as the behavioural reference."""
    block: np.ndarray = np.empty((len(rows), dimensions), dtype="<f4")
    names = []
    for offset, (position, chunk_id, filename, content, metadata, embedding) in enumerate(rows):
        if (
            position != start + offset
            or not isinstance(chunk_id, str)
            or not (filename is None or isinstance(filename, str))
            or not isinstance(content, str)
            or not isinstance(metadata, str)
            or not isinstance(embedding, bytes)
            or len(embedding) != width
        ):
            raise module._failure("index_unreadable")
        try:
            parsed = json.loads(metadata)
        except ValueError as exc:
            raise module._failure("index_unreadable", exc) from exc
        if not isinstance(parsed, dict) or parsed.get("filename") != filename:
            raise module._failure("index_unreadable")
        module._digest_row(digest, position, chunk_id, filename, content, metadata, embedding)
        block[offset] = np.frombuffer(embedding, dtype="<f4")
        names.append(filename)
    if not np.isfinite(block).all():
        raise module._failure("index_unreadable")
    norms = np.sqrt(np.einsum("ij,ij->i", block, block, dtype=np.float64))
    if not np.all((norms == 0.0) | (np.abs(norms - 1.0) <= module._NORM_TOLERANCE)):
        raise module._failure("index_unreadable")
    return block, names


DIMENSIONS = 16


def _rows(count: int = 24) -> list[tuple]:
    rng = np.random.default_rng(16)
    vectors = rng.standard_normal((count, DIMENSIONS)).astype("<f4")
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    rows = []
    for index in range(count):
        filename = None if index % 7 == 0 else f"fïle{index % 3}.pdf"
        metadata = canonical_metadata({"filename": filename, "page_number": index, "t": "é∑"})
        rows.append(
            (index, f"id-{index}", filename, f"Text ✓ {index}", metadata, vectors[index].tobytes())
        )
    return rows


def _outcome(validate: Any, rows: list[tuple]) -> tuple:
    digest = hashlib.sha256()
    try:
        block, names = validate(rows, 0, DIMENSIONS * 4, DIMENSIONS, digest)
    except DocumentIndexError as exc:
        return ("refused", exc.category)
    return ("accepted", digest.hexdigest(), block.tobytes(), names)


def _changed(index: int, field: int, value: object) -> list[tuple]:
    rows = [list(row) for row in _rows()]
    rows[index][field] = value
    return [tuple(row) for row in rows]


_GOOD = _rows()
_CASES = {
    "valid": _GOOD,
    "position gap": _changed(3, 0, 99),
    "id not text": _changed(2, 1, b"x"),
    "filename not text": _changed(4, 2, 7),
    "content missing": _changed(5, 3, None),
    "metadata bytes": _changed(6, 4, b"{}"),
    "metadata not json": _changed(6, 4, "{"),
    "metadata a list": _changed(6, 4, "[]"),
    "metadata trailing space": _changed(6, 4, _GOOD[6][4] + " "),
    "metadata leading space": _changed(6, 4, " " + _GOOD[6][4]),
    "metadata extra value": _changed(6, 4, _GOOD[6][4] + "{}"),
    "metadata other filename": _changed(8, 4, canonical_metadata({"filename": "other.pdf"})),
    "metadata NaN": _changed(8, 4, '{"filename":"fïle2.pdf","x":NaN}'),
    "metadata duplicate key": _changed(8, 4, '{"filename":"x","filename":"fïle2.pdf"}'),
    "vector short": _changed(9, 5, _GOOD[9][5][:-4]),
    "vector long": _changed(9, 5, _GOOD[9][5] + bytes(4)),
    "vector empty": _changed(9, 5, b""),
    "vector text": _changed(9, 5, "x" * DIMENSIONS * 4),
    "vector bytearray": _changed(9, 5, bytearray(_GOOD[9][5])),
    "vector NaN": _changed(10, 5, np.full(DIMENSIONS, np.nan, "<f4").tobytes()),
    "vector not unit": _changed(10, 5, np.ones(DIMENSIONS, "<f4").tobytes()),
    "vector zero": _changed(10, 5, bytes(DIMENSIONS * 4)),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_column_validation_decides_exactly_like_the_per_row_reference(case: str) -> None:
    rows = _CASES[case]
    assert _outcome(module._validate_block, rows) == _outcome(_reference_validate, rows)


def test_a_non_integer_position_is_refused_as_unreadable() -> None:
    """Stricter than S1, which raised an unclassified error. Unreachable: INTEGER PRIMARY KEY."""
    with pytest.raises(DocumentIndexError) as raised:
        module._validate_block(_changed(3, 0, 3.0), 0, DIMENSIONS * 4, DIMENSIONS, hashlib.sha256())
    assert raised.value.category == "index_unreadable"


# --- P9/P12 instrument: a child's peak excludes its parent's high-water mark ----------


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux ru_maxrss survives execve; VmHWM does not"
)
def test_a_benchmark_child_peak_excludes_the_parent_high_water_mark(tmp_path: Path) -> None:
    """The S3 Linux P9 figure (about 350 MB for every case) was the parent's ``ru_maxrss``."""
    ballast = b"\x01" * (512 * 2**20)  # resident in this (parent) process
    completed = run_offline_python(
        [sys.executable, "-m", "scripts.document_index_benchmark", str(tmp_path), "memory"]
        + ["sqlite", "384", "200"],
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr[-1_500:]
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert len(ballast) == 512 * 2**20
    assert result["peak_source"] == "VmHWM"
    assert result["peak_reset_at_baseline"] is True
    assert result["peak_mb"] < 512, result
    assert result["P9_peak_delta_mb"] < 100, result


@pytest.mark.parametrize("kind", ["numpy", "sqlite", "sqlcipher"])
def test_the_peak_metric_sees_a_controlled_native_allocation(tmp_path: Path, kind: str) -> None:
    """Positive control: 64 MiB allocated natively after the baseline shows in the P9 metric.

    The parent holds 256 MiB of ballast, so on Linux an inherited high-water mark would also
    break the upper bound. NumPy, the stdlib SQLite page cache and the SQLCipher keyed page
    cache (codec included) are each counted; the allocation is freed before the peak is read.
    """
    ballast = b"\x01" * (256 * 2**20)
    completed = run_offline_python(
        [sys.executable, "-m", "scripts.document_index_benchmark", str(tmp_path)]
        + ["memory-control", kind, "64"],
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr[-1_500:]
    result = json.loads(completed.stdout.strip().splitlines()[-1])
    assert len(ballast) == 256 * 2**20
    assert result["touched"] > 0
    assert 0.8 * 64 <= result["peak_delta_mb"] <= 3 * 64, result
    if sys.platform == "linux":
        assert result["peak_source"] == "VmHWM"
        assert result["peak_reset_at_baseline"] is True
        assert result["peak_mb"] < 256, result
