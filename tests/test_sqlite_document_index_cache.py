"""Vector cache, concurrency and cross-process behaviour of the SQLite document index (SEC-2 S1).

Contract section 5.1. The concurrency cases are the C1 and C4–C6 benchmarks run as tests at
reduced size: they check correctness (no error, no mixed or uncommitted generation), not speed.
"""

from __future__ import annotations

import json
import logging
import random
import shutil
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path

import numpy as np
import pytest

from src.documents.chunker import DocumentChunk
from src.documents.index_types import DocumentIndexError
from src.documents.sqlite_index import (
    MAX_CACHE_MAX_MB,
    MIN_CACHE_MAX_MB,
    CacheEntry,
    SqliteDocumentStore,
    VectorCache,
    _Reservation,
    configure_vector_cache,
    validate_cache_max_mb,
)
from tests.document_index_support import SCOPE, LookupEmbedder, chunks_for, open_store

REPO_ROOT = Path(__file__).resolve().parents[1]
MB = 1024 * 1024


class ArrayEmbedder:
    """Fast embedder for large synthetic indexes: text ``r<i>`` is row ``i`` of a matrix."""

    name = "lookup-test-v1"

    def __init__(self, matrix: np.ndarray, queries: dict[str, np.ndarray] | None = None) -> None:
        self.matrix = matrix
        self.queries = dict(queries or {})

    def embed_texts(self, texts: list[str]) -> list:
        return [
            self.queries[text] if text in self.queries else self.matrix[int(text[1:])]
            for text in texts
        ]


def _big_index(path: Path, rows: int, dimensions: int, seed: int = 0) -> ArrayEmbedder:
    matrix = np.random.default_rng(seed).standard_normal((rows, dimensions)).astype("<f4")
    embedder = ArrayEmbedder(matrix, {"q": matrix[0] + 0.01})
    store = open_store(path, embedder, cache=VectorCache(MIN_CACHE_MAX_MB))  # type: ignore[arg-type]
    store.replace_chunks(
        [
            DocumentChunk(id=f"r{i}", text=f"r{i}", metadata={"filename": f"f{i % 3}.pdf"})
            for i in range(rows)
        ]
    )
    store.close()
    return embedder


# --- ceiling and accounting ----------


@pytest.mark.parametrize("value", [MIN_CACHE_MAX_MB - 1, MAX_CACHE_MAX_MB + 1, 0, -5, True, 64.0])
def test_cache_ceiling_outside_the_range_is_refused(value) -> None:
    with pytest.raises(ValueError):
        validate_cache_max_mb(value)


def test_cache_ceiling_range_and_default() -> None:
    assert VectorCache().ceiling_bytes == 256 * MB
    assert VectorCache(MIN_CACHE_MAX_MB).ceiling_bytes == 32 * MB
    assert VectorCache(MAX_CACHE_MAX_MB).ceiling_bytes == 4096 * MB


def test_process_cache_cannot_be_reconfigured_after_creation(monkeypatch) -> None:
    import src.documents.sqlite_index as module

    monkeypatch.setattr(module, "_CACHE", None)
    configure_vector_cache(64)
    assert configure_vector_cache(64).ceiling_bytes == 64 * MB
    with pytest.raises(RuntimeError):
        configure_vector_cache(128)


def test_c1_accounted_bytes_never_exceed_the_ceiling(tmp_path: Path) -> None:
    """C1: ceiling 32 MB, ten maximum-size (5,000 x 1,024) indexes queried in random order."""
    source = tmp_path / "source.sqlite3"
    embedder = _big_index(source, 5000, 1024)
    cache = VectorCache(MIN_CACHE_MAX_MB)
    stores = []
    for number in range(10):
        path = tmp_path / f"ws{number}" / "index.sqlite3"
        path.parent.mkdir()
        shutil.copyfile(source, path)
        stores.append(open_store(path, embedder, cache=cache))  # type: ignore[arg-type]
    order = random.Random(4).choices(range(10), k=30)

    for number in order:
        [top] = stores[number].query("q", top_k=1)
        assert top.text == "r0"
        stats = cache.stats()
        assert stats["bytes_in_use"] <= cache.ceiling_bytes
        assert stats["peak_bytes"] <= cache.ceiling_bytes
        assert stats["entries"] <= 1

    stats = cache.stats()
    assert stats["evictions"] > 0 and stats["loads"] > 1
    entry_bytes = 5000 * (1024 * 4 + 8 + 4) + len(b"f0.pdf") * 3
    assert stats["bytes_in_use"] == entry_bytes


def _reserved(cache: VectorCache, path_key: str, nbytes: int) -> _Reservation:
    reservation = cache.reserve(path_key, nbytes)
    assert reservation is not None
    return reservation


def _entry(key_suffix: str, nbytes: int) -> CacheEntry:
    return CacheEntry(
        key=(f"/p/{key_suffix}", "id", "s", 1, "m", 4, 1),
        matrix=np.zeros((0, 4), "<f4"),
        positions=np.zeros(0, np.int64),
        codes=np.zeros(0, np.int32),
        filenames={},
        keyed=False,
        nbytes=nbytes,
    )


def test_evicted_entry_still_referenced_keeps_counting_until_released() -> None:
    cache = VectorCache(32)
    reservation = _reserved(cache, "/p/a", 20 * MB)
    held = cache.publish(reservation, _entry("a", 20 * MB))  # referenced by an in-flight call

    assert cache.reserve("/p/b", 20 * MB) is None  # cannot evict a referenced entry
    cache.invalidate_path("/p/a", "replace")  # detaches it, but the reader still holds it
    assert cache.bytes_in_use == 20 * MB
    assert cache.reserve("/p/b", 20 * MB) is None
    cache.release(held)
    assert cache.bytes_in_use == 0
    assert cache.reserve("/p/b", 20 * MB) is not None


def test_unreferenced_lru_entries_are_evicted_to_admit_a_new_one() -> None:
    cache = VectorCache(32)
    for name in ("a", "b", "c"):
        entry = cache.publish(_reserved(cache, f"/p/{name}", 10 * MB), _entry(name, 10 * MB))
        cache.release(entry)
    cache.lookup(("/p/a", "id", "s", 1, "m", 4, 1))  # a becomes most recently used
    cache.release(cache._entries[("/p/a", "id", "s", 1, "m", 4, 1)])

    assert cache.reserve("/p/d", 12 * MB) is not None
    assert [key[0] for key in cache._entries] == ["/p/c", "/p/a"]
    assert cache.stats()["evictions"] == 1


def test_publication_after_invalidation_or_retirement_is_never_resident() -> None:
    cache = VectorCache(32)
    reservation = _reserved(cache, "/p/a", MB)
    cache.invalidate_path("/p/a", "replace")
    entry = cache.publish(reservation, _entry("a", MB))
    assert not entry.resident and cache.stats()["entries"] == 0 and cache.bytes_in_use == MB
    cache.release(entry)
    assert cache.bytes_in_use == 0

    reservation = _reserved(cache, "/p/a", MB)
    cache.retire("/p/a", "id")
    entry = cache.publish(reservation, _entry("a", MB))
    assert not entry.resident and cache.is_retired("/p/a", "id")
    cache.release(entry)
    assert cache.bytes_in_use == 0


def test_admission_rejection_streams_with_bounded_memory_and_identical_results(
    tmp_path: Path,
) -> None:
    path = tmp_path / "index.sqlite3"
    embedder = _big_index(path, 5000, 1024)
    cached_store = open_store(path, embedder, cache=VectorCache(64))  # type: ignore[arg-type]
    cached = cached_store.query("q", top_k=12)
    cached_store.close()
    tight = VectorCache(MIN_CACHE_MAX_MB)
    blocker = tight.publish(_reserved(tight, "/blocker", 30 * MB), _entry("blocker", 30 * MB))
    store = open_store(path, embedder, cache=tight)  # type: ignore[arg-type]

    tracemalloc.start()
    try:
        streamed = store.query("q", top_k=12)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        tight.release(blocker)

    assert [(c.text, c.distance) for c in streamed] == [(c.text, c.distance) for c in cached]
    assert tight.stats()["admission_rejected"] == 1 and tight.stats()["entries"] == 1
    matrix_bytes = 5000 * 1024 * 4
    assert peak < matrix_bytes / 2, peak  # one 512-row block plus per-row arrays, not the matrix


def test_concurrent_population_of_different_indexes_respects_the_ceiling(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    embedder = _big_index(source, 3000, 1024, seed=2)
    cache = VectorCache(MIN_CACHE_MAX_MB)
    stores = []
    for number in range(6):
        path = tmp_path / f"ws{number}" / "index.sqlite3"
        path.parent.mkdir()
        shutil.copyfile(source, path)
        stores.append(open_store(path, embedder, cache=cache))  # type: ignore[arg-type]
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(stores))

    def run(store: SqliteDocumentStore) -> None:
        try:
            barrier.wait()
            for _ in range(5):
                assert store.query("q", top_k=1)[0].text == "r0"
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert cache.stats()["peak_bytes"] <= cache.ceiling_bytes
    assert cache.stats()["admission_rejected"] > 0


def test_numpy_memory_error_is_a_resource_failure_and_caches_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    import src.documents.sqlite_index as module

    cache = VectorCache(32)
    embedder = LookupEmbedder()
    store = open_store(tmp_path / "index.sqlite3", embedder, cache=cache)
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    embedder.vectors["q"] = [1.0, 0, 0, 0]

    def exhausted(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(module, "score_rows", exhausted)
    with pytest.raises(DocumentIndexError) as raised:
        store.query("q", top_k=1)
    monkeypatch.undo()

    assert raised.value.category == "index_resource_exhausted"
    assert isinstance(raised.value.__cause__, MemoryError)
    assert store.query("q", top_k=1)  # the file was not marked unreadable


def test_integrity_failure_on_load_inserts_nothing(tmp_path: Path) -> None:
    import sqlite3
    from contextlib import closing

    cache = VectorCache(32)
    embedder = LookupEmbedder()
    path = tmp_path / "index.sqlite3"
    store = open_store(path, embedder, cache=cache)
    store.replace_chunks(chunks_for(np.eye(4), embedder))
    embedder.vectors["q"] = [1.0, 0, 0, 0]
    with closing(sqlite3.connect(path)) as tamper:  # changes rows but not the digest
        tamper.execute("UPDATE chunks SET content = 'changed' WHERE position = 3")
        tamper.commit()

    with pytest.raises(DocumentIndexError) as raised:
        store.query("q", top_k=1)

    assert raised.value.category == "index_unreadable"
    assert cache.stats()["entries"] == 0 and cache.bytes_in_use == 0


def test_recreated_file_never_uses_an_entry_of_the_old_file(tmp_path: Path) -> None:
    """Negative-control target: a key without ``index_id`` would serve the stale matrix here."""
    cache = VectorCache(32)
    path = tmp_path / "index.sqlite3"
    embedder = LookupEmbedder({"q": [1.0, 0, 0]})
    old = open_store(path, embedder, cache=cache)
    old.replace_chunks(chunks_for(np.eye(3), embedder, prefix="old"))
    old.query("q", top_k=1)
    [stale] = list(cache._entries.values())
    old.close()  # last store: entries dropped
    path.unlink()
    new = open_store(path, embedder, cache=cache)
    new.replace_chunks(chunks_for(np.eye(3)[::-1], embedder, prefix="new"))
    assert new.current_generation() == stale.key[3]  # same path, same generation number
    # A stale survivor of the old file (as a missed invalidation would leave it).
    survivor = cache.publish(_reserved(cache, stale.path_key, stale.nbytes), stale)
    cache.release(survivor)

    [top] = new.query("q", top_k=1)

    assert top.text == "new2"
    assert cache.stats()["entries"] == 1 and survivor not in cache._entries.values()


def test_cache_reports_only_content_free_counters(tmp_path: Path, caplog) -> None:
    canary_name, canary_text, canary_scope = "CANARYFILE-91.pdf", "CANARYTEXT-55", "canary-t/ws"
    cache = VectorCache(32)
    embedder = LookupEmbedder({canary_text: [1.0, 0], "q": [1.0, 0], "other": [0, 1.0]})
    path = tmp_path / "index.sqlite3"
    caplog.set_level(logging.DEBUG)
    store = open_store(path, embedder, cache=cache, scope=canary_scope)
    store.replace_chunks(
        [
            DocumentChunk(id="k1", text=canary_text, metadata={"filename": canary_name}),
            DocumentChunk(id="k2", text="other", metadata={"filename": canary_name}),
        ]
    )
    store.query("q", top_k=1)
    cache.reserve("/other", cache.ceiling_bytes)  # forces the next load to evict and stream
    store.replace_chunks([DocumentChunk(id="k3", text="other", metadata={})])
    store.query("q", top_k=1)
    store.retire()
    with pytest.raises(DocumentIndexError):
        store.query("q", top_k=1)

    stats = cache.stats()
    assert set(stats) == {
        "hits",
        "misses",
        "loads",
        "evictions",
        "admission_rejected",
        "invalidations",
        "load_ms",
        "bytes_in_use",
        "peak_bytes",
        "entries",
        "ceiling_bytes",
    }
    assert set(stats["invalidations"]) == {
        "replace",
        "reset",
        "retire",
        "commit_unknown",
        "integrity",
        "close",
    }
    emitted = json.dumps(stats) + caplog.text
    for canary in (canary_name, canary_text, canary_scope, str(path), "k1", "k2"):
        assert canary not in emitted
    assert "category=index_retired" in caplog.text


# --- concurrency (C4, C5) ----------


def _generation_chunks(generation: int, embedder: LookupEmbedder) -> list[DocumentChunk]:
    rng = np.random.default_rng(generation)
    return chunks_for(rng.standard_normal((40, 16)), embedder, prefix=f"g{generation}-")


@pytest.mark.parametrize("keyed", [False, True])
def test_c4_queries_never_mix_generations_during_replacements(tmp_path: Path, keyed: bool) -> None:
    key = bytes(range(32)) if keyed else None
    cache = VectorCache(64)
    embedder = LookupEmbedder({"q": np.ones(16)})
    paths = [tmp_path / f"ws{n}" / "index.sqlite3" for n in range(2)]
    writers = []
    for number, path in enumerate(paths):
        store = open_store(path, embedder, cache=cache, key=key, scope=f"t/ws{number}")
        store.replace_chunks(_generation_chunks(0, embedder))
        writers.append(store)
    readers = [
        open_store(paths[n % 2], embedder, cache=cache, key=key, scope=f"t/ws{n % 2}")
        for n in range(4)
    ]
    for generation in range(1, 16):
        _generation_chunks(generation, embedder)  # register texts before threads start
    stop = threading.Event()
    errors: list[BaseException] = []
    mixed: list[set[str]] = []

    def read(store: SqliteDocumentStore) -> None:
        while not stop.is_set():
            try:
                prefixes = {c.text.split("-")[0] for c in store.query("q", top_k=10)}
                if len(prefixes) != 1:
                    mixed.append(prefixes)
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)
                return

    threads = [threading.Thread(target=read, args=(reader,)) for reader in readers]
    for thread in threads:
        thread.start()
    try:
        for generation in range(1, 16):
            writers[0].replace_chunks(_generation_chunks(generation, embedder))
            time.sleep(0.01)
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert not errors and not mixed
    assert {c.text.split("-")[0] for c in readers[0].query("q", top_k=10)} == {"g15"}


def test_c5_no_call_returns_rows_after_retirement_returns(tmp_path: Path) -> None:
    cache = VectorCache(32)
    embedder = LookupEmbedder({"q": np.ones(16)})
    path = tmp_path / "index.sqlite3"
    owner = open_store(path, embedder, cache=cache)
    owner.replace_chunks(_generation_chunks(0, embedder))
    readers = [open_store(path, embedder, cache=cache) for _ in range(4)]
    retired_at: list[float] = []
    late_rows: list[float] = []
    errors: list[BaseException] = []
    stop = threading.Event()

    def read(store: SqliteDocumentStore) -> None:
        while not stop.is_set():
            started = time.perf_counter()
            try:
                rows = store.query("q", top_k=5)
            except DocumentIndexError as exc:
                if exc.category != "index_retired":
                    errors.append(exc)
                continue
            except BaseException as exc:  # a thread's exception is otherwise lost
                errors.append(exc)
                return
            if rows and retired_at and started > retired_at[0]:
                late_rows.append(started)

    threads = [threading.Thread(target=read, args=(reader,)) for reader in readers]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    owner.retire()
    retired_at.append(time.perf_counter())
    time.sleep(0.05)
    stop.set()
    for thread in threads:
        thread.join()

    assert not errors
    assert not late_rows


# --- a second process ----------

_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from src.documents.index_types import DocumentIndexError
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache
from tests.document_index_support import LookupEmbedder
key = bytes.fromhex(sys.argv[4]) if sys.argv[4] != "-" else None
store = SqliteDocumentStore(Path(sys.argv[2]), LookupEmbedder({"q": [1.0] * 16}),
    scope=sys.argv[3], embedding_model="lookup-test-v1", encryption_key=key, cache=VectorCache(32))
print("ready", flush=True)
for line in sys.stdin:
    try:
        rows = store.query("q", top_k=5)
        print(json.dumps({"texts": [r.text for r in rows]}), flush=True)
    except DocumentIndexError as exc:
        print(json.dumps({"error": exc.category}), flush=True)
"""


@pytest.mark.parametrize("keyed", [False, True])
def test_second_process_sees_replacement_and_retirement(tmp_path: Path, keyed: bool) -> None:
    key = bytes(range(32)) if keyed else None
    path = tmp_path / "index.sqlite3"
    embedder = LookupEmbedder({"q": np.ones(16)})
    owner = open_store(path, embedder, cache=VectorCache(32), key=key)
    owner.replace_chunks(_generation_chunks(0, embedder))
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CHILD,
            str(REPO_ROOT),
            str(path),
            SCOPE,
            key.hex() if key else "-",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=REPO_ROOT,
    )
    stdin, stdout = child.stdin, child.stdout
    assert stdin is not None and stdout is not None

    def ask() -> dict:
        stdin.write("query\n")
        stdin.flush()
        return json.loads(stdout.readline())

    try:
        assert stdout.readline().strip() == "ready"
        # The child's ordered result must equal the owner's: same generation *and* same ranking,
        # so a stale cached matrix paired with fresh rows cannot pass.
        assert ask() == {"texts": [c.text for c in owner.query("q", top_k=5)]}
        owner.replace_chunks(_generation_chunks(1, embedder))
        expected = [c.text for c in owner.query("q", top_k=5)]
        assert {text.split("-")[0] for text in expected} == {"g1"}
        assert ask() == {"texts": expected}
        owner.retire()
        assert ask() == {"error": "index_retired"}
    finally:
        stdin.close()
        child.wait(timeout=30)
        owner.close()
