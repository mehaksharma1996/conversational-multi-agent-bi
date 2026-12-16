# ruff: noqa: B023
# B023: each timing closure is defined and consumed inside the same loop iteration.
"""SEC-2 S3: the ``document_index`` benchmark group (contract section 10, P1-P13).

Run through the repository runner, which adds the threshold table to its report::

    python -m scripts.run_benchmarks --only document_index
    python -m scripts.run_benchmarks --only document_index --quick     # smoke sizes, no verdicts

It replaces the S1/S2 prototype scripts as the reproduction path. It is never a CI gate: the
verdicts compare against the contract's thresholds and the fixed section 9 Chroma S0 values, and a
slow result is reported, never raised. Cold opens, memory and concurrency run in fresh child
processes through the dotenv-isolated boundary. Every vector, key and text is synthetic; results
carry timings and sizes only.
"""

from __future__ import annotations

import gc
import json
import os
import platform
import random
import shutil
import sqlite3
import statistics
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from importlib import metadata
from pathlib import Path
from time import perf_counter
from typing import Any

from scripts.offline_execution import ensure_offline_module, run_offline_python

if __name__ == "__main__":
    ensure_offline_module("scripts.document_index_benchmark")

import numpy as np  # noqa: E402 - offline boundary must run first

from packages.evaluation.fakes import HashingEmbedder  # noqa: E402
from src.documents.chunker import DocumentChunk  # noqa: E402
from src.documents.embedding_cache import (  # noqa: E402
    CachingTextEmbedder,
    EmbeddingVectorCache,
)
from src.documents.index_types import DocumentIndexError  # noqa: E402
from src.documents.retriever import DocumentRetriever  # noqa: E402
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache  # noqa: E402

SEED = 20261213
KEY = bytes(range(32))  # fixed synthetic benchmark key; not a secret
BACKENDS = ("sqlite", "sqlite-keyed")
MAX_CHUNKS = 5_000
DEFAULT_CEILING_MB = 256
VOCAB = (
    "approval threshold manager review refund exception escalation vendor payment control audit "
    "invoice policy compliance budget variance quarterly revenue churn retention customer segment "
    "region forecast margin discount contract renewal procurement expense travel receipt incident "
    "security response retention schedule archive record finance treasury liquidity covenant "
    "inventory supplier logistics delivery warehouse shipment backlog pricing tier subscription "
    "onboarding training certification governance risk register mitigation owner deadline report"
).split()
QUESTIONS = (
    "What approval threshold requires manager review?",
    "How are refund exceptions escalated?",
    "Which vendor payment controls does the audit cover?",
    "What is the quarterly revenue variance by region?",
    "How is customer churn retention reported?",
    "What security incident response deadline applies?",
)

# Contract section 9 Chroma S0 values (p95 ms, q/s, MB) that the section 10 thresholds refer to.
CHROMA_S0_DENSE_P95_MS: dict[int, float] = {384: 10.8, 1024: 14.7}
CHROMA_S0_HYBRID_P95_MS: dict[int, float] = {384: 36.9, 1024: 43.4}
CHROMA_S0_THROUGHPUT_QPS = 133.0
CHROMA_S0_PEAK_MB: dict[int, float] = {384: 82.8, 1024: 104.7}
INTERACTIVE_BUDGET_MS = 2_000.0  # docs/operations/request-budgets.md, interactive class


class _Profile:
    def __init__(
        self,
        *,
        dims: tuple[int, ...],
        chunk_counts: tuple[int, ...],
        reps: int,
        cold_runs: int,
        memory_runs: int,
        many_counts: tuple[int, ...],
        concurrency_seconds: float,
        replacements: int,
    ) -> None:
        self.dims = dims
        self.chunk_counts = chunk_counts
        self.reps = reps
        self.cold_runs = cold_runs
        self.memory_runs = memory_runs
        self.many_counts = many_counts
        self.concurrency_seconds = concurrency_seconds
        self.replacements = replacements

    @property
    def largest(self) -> int:
        return max(self.chunk_counts)


STANDARD = _Profile(
    dims=(384, 1024),
    chunk_counts=(169, 1_693, MAX_CHUNKS),
    reps=300,
    cold_runs=10,
    memory_runs=3,
    many_counts=(1, 8, 32),
    concurrency_seconds=8.0,
    replacements=5,
)
QUICK = _Profile(
    dims=(384,),
    chunk_counts=(200,),
    reps=20,
    cold_runs=2,
    memory_runs=1,
    many_counts=(1, 2),
    concurrency_seconds=1.0,
    replacements=2,
)


# --- workload ----------


class _LookupEmbedder:
    """Precomputed vectors, so embedding cost is excluded from every timing."""

    def __init__(self, table: dict[str, list[float]], fallback: Callable[[str], list[float]]):
        self.table, self.fallback = table, fallback

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self.table[text] if text in self.table else self.fallback(text) for text in texts]


#: Embedder-to-index interfaces (SEC-2 S3 array-native amendment). The vectors are the same
#: workload in every case; only how they reach the index differs.
#:
#: * ``list``: the original benchmark embedder, float64 Python lists. Kept unchanged as the
#:   regression comparison with every earlier S1-S3 figure.
#: * ``production-list``: a model-like embedder holding float32 rows (what
#:   ``SentenceTransformer.encode`` returns), handed over as ``.tolist()``. This is the production
#:   path before the amendment, and the compatibility path list-only consumers still use.
#: * ``array``: the same float32 rows through ``embed_array`` (``ArrayTextEmbedder``): the
#:   production MCP/Streamlit path after the amendment.
#: * ``array-cached``: ``array`` behind the production ``CachingTextEmbedder`` (the API path).
#: * ``array-bound``: ``array-cached`` with ``bind_workspace=True``, exactly as
#:   ``packages/retrieval/service.py`` composes it for the API (amendment A1, 2026-12-15).
INTERFACES = ("list", "production-list", "array", "array-cached", "array-bound")


class _ModelLikeEmbedder:
    """Row lookup in one float32 matrix: a fresh array per call, like ``model.encode``.

    Embedding cost stays excluded (it is a lookup), but the result has the production type and
    dtype, so the index does exactly the conversion work it does in production.
    """

    def __init__(self, table: dict[str, list[float]], *, array_native: bool) -> None:
        self.rows = {text: row for row, text in enumerate(table)}
        self.matrix: np.ndarray = np.asarray(list(table.values()), dtype=np.float32)
        self.array_native = array_native

    def embed_array(self, texts: list[str]) -> np.ndarray:
        result: np.ndarray = self.matrix[[self.rows[text] for text in texts]]
        return result

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = self.embed_array(texts).tolist()
        return vectors


def interface_embedder(base: _LookupEmbedder, interface: str) -> Any:
    """The embedder for ``interface`` over ``base``'s complete table (fill the table first)."""
    if interface == "list":
        return base
    if interface not in INTERFACES:
        raise ValueError(f"Unknown embedder interface {interface!r}.")
    model = _ModelLikeEmbedder(base.table, array_native=interface != "production-list")
    if interface in ("array-cached", "array-bound"):
        return CachingTextEmbedder(
            model,
            EmbeddingVectorCache(),
            tenant_id="bench",
            workspace_id="ws",
            model_identity="bench-lookup",
            bind_workspace=interface == "array-bound",
        )
    return model


def make_chunks(count: int, seed: int) -> list[DocumentChunk]:
    rng = random.Random(seed)
    return [
        DocumentChunk(
            id=f"doc{index % 5}-c{index}",
            text=f"Section {index}. "
            + " ".join(rng.choice(VOCAB) for _ in range(rng.randint(110, 140)))
            + ".",
            metadata={
                "filename": f"file{index % 5}.pdf",
                "chunk_index": index,
                "page_number": 1 + index // 10,
            },
        )
        for index in range(count)
    ]


def workload(dim: int, count: int) -> tuple[list[DocumentChunk], _LookupEmbedder, str]:
    """The S1/S2 workloads: hashing vectors at 1,024-d, seeded random unit vectors at 384-d."""
    chunks = make_chunks(count, SEED + count + dim)
    texts = [chunk.text for chunk in chunks]
    if dim == 1024:
        hashing = HashingEmbedder()
        table = dict(zip(texts, hashing.embed_texts(texts), strict=True))
        table |= {question: hashing.embed_texts([question])[0] for question in QUESTIONS}
        return chunks, _LookupEmbedder(table, lambda t: hashing.embed_texts([t])[0]), "hashing"
    rng = np.random.default_rng(SEED + count)
    base = rng.standard_normal((count, dim))
    base /= np.linalg.norm(base, axis=1, keepdims=True)
    table = {text: vector.tolist() for text, vector in zip(texts, base, strict=True)}
    for index, question in enumerate(QUESTIONS):
        vector = base[(index * 997) % count] + 0.6 * rng.standard_normal(dim) / np.sqrt(dim)
        table[question] = (vector / np.linalg.norm(vector)).tolist()

    def fallback(text: str) -> list[float]:
        seed = sum(text.encode("utf-8")) % 2**32
        vector = np.random.default_rng(seed).standard_normal(dim)
        return list(vector / np.linalg.norm(vector))

    return chunks, _LookupEmbedder(table, fallback), "random-unit"


def open_store(
    backend: str, path: Path, embedder: Any, cache: VectorCache | None = None
) -> SqliteDocumentStore:
    return SqliteDocumentStore(
        path,
        embedder,
        scope="bench/ws",
        embedding_model="bench-lookup",
        encryption_key=KEY if backend == "sqlite-keyed" else None,
        cache=cache if cache is not None else VectorCache(DEFAULT_CEILING_MB),
    )


def percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {
        "n": len(ordered),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[index], 3),
        "max": round(ordered[-1], 3),
    }


def _timed(call: Callable[[], object], reps: int, warmup: int = 20) -> dict[str, float]:
    for _ in range(min(warmup, reps)):
        call()
    samples = []
    for _ in range(reps):
        started = perf_counter()
        call()
        samples.append((perf_counter() - started) * 1_000)
    return percentiles(samples)


def memory_mb() -> tuple[float, float]:
    """(peak, current) working set of this process in MiB."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                *[(f"f{index}", ctypes.c_size_t) for index in range(6)],
            ]

        counters = _Counters()
        counters.cb = ctypes.sizeof(_Counters)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_Counters),
            wintypes.DWORD,
        ]
        kernel.K32GetProcessMemoryInfo(
            kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        return counters.PeakWorkingSetSize / 2**20, counters.WorkingSetSize / 2**20
    # Linux: VmHWM, not ru_maxrss. ru_maxrss survives execve, so a child started by a large parent
    # reports the parent's high-water mark (SEC-2 S3 P9: every child read about 350 MB on CI).
    status = _proc_status_mb()
    if "VmHWM" in status and "VmRSS" in status:
        return status["VmHWM"], status["VmRSS"]
    with open("/proc/self/statm", encoding="ascii") as handle:
        current = int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    legacy = legacy_peak_mb()
    return (legacy if legacy is not None else current), current


def legacy_peak_mb() -> float | None:
    """The pre-correction Linux peak, ``ru_maxrss`` (survives execve); ``None`` on Windows."""
    if sys.platform == "win32":
        return None
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _proc_status_mb() -> dict[str, float]:
    """``VmHWM`` and ``VmRSS`` of this process from ``/proc/self/status``, in MiB."""
    values: dict[str, float] = {}
    try:
        with open("/proc/self/status", encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("VmHWM", "VmRSS"):
                    values[key] = int(rest.split()[0]) / 1024
    except OSError:
        return {}
    return values


def reset_peak() -> bool:
    """Reset this process's peak RSS to its current RSS (Linux >= 4.0); ``False`` if unsupported.

    The measured peak then starts at the baseline, so workload setup before the baseline cannot
    be counted. Windows has no equivalent; its child processes start with a fresh peak, and the
    pre-baseline peak is reported so a reader can see whether setup dominated it.
    """
    if sys.platform != "linux":
        return False
    try:
        with open("/proc/self/clear_refs", "w", encoding="ascii") as handle:
            handle.write("5")
    except OSError:
        return False
    return True


# --- in-process cases (P1-P4, P6-P8) ----------


def in_process(backend: str, dim: int, count: int, workdir: Path, profile: _Profile) -> dict:
    chunks, embedder, kind = workload(dim, count)
    directory = workdir / f"main-{backend}-{dim}-{count}"
    shutil.rmtree(directory, ignore_errors=True)
    store = open_store(backend, directory / "index.sqlite3", embedder)
    result: dict[str, Any] = {"vectors": kind}
    try:
        store.replace_chunks(chunks)
        replacements = []
        for _ in range(profile.replacements):
            started = perf_counter()
            store.replace_chunks(chunks)
            replacements.append((perf_counter() - started) * 1_000)
        result["P6_replace_ms"] = percentiles(replacements)
        turn = {"i": 0}

        def question() -> str:
            turn["i"] = (turn["i"] + 1) % len(QUESTIONS)
            return QUESTIONS[turn["i"]]

        result["P1_query_ms"] = _timed(lambda: store.query(question(), top_k=12), profile.reps)
        result["P2_filtered_ms"] = _timed(
            lambda: store.query(question(), top_k=12, where={"filename": "file3.pdf"}),
            profile.reps,
        )
        for hybrid in (False, True):
            retriever = DocumentRetriever(store, max_distance=0.7, default_top_k=4, hybrid=hybrid)
            label = "P4_hybrid_ms" if hybrid else "P3_dense_ms"
            result[label] = _timed(lambda: retriever.retrieve(question()), min(profile.reps, 150))
        latencies: list[float] = []
        errors: list[str] = []
        guard = threading.Lock()

        def worker(_: int) -> None:
            local = []
            for index in range(40):
                started = perf_counter()
                try:
                    store.query(QUESTIONS[index % len(QUESTIONS)], top_k=12)
                except DocumentIndexError as exc:
                    with guard:
                        errors.append(exc.category)
                    continue
                local.append((perf_counter() - started) * 1_000)
            with guard:
                latencies.extend(local)

        started = perf_counter()
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(worker, range(8)))
        wall = perf_counter() - started
        result["P8_8x40_ms"] = percentiles(latencies) | {
            "throughput_qps": round(len(latencies) / wall, 1),
            "errors": len(errors),
        }
        resets = []
        for _ in range(3):
            started = perf_counter()
            store.reset()
            resets.append((perf_counter() - started) * 1_000)
            store.replace_chunks(chunks)
        result["P7_reset_ms"] = percentiles(resets)
    finally:
        store.close()
    gc.collect()
    removals = []
    for index in range(3):
        target = workdir / f"expire-{backend}-{dim}-{count}-{index}"
        shutil.rmtree(target, ignore_errors=True)
        temporary = open_store(backend, target / "index.sqlite3", embedder)
        temporary.replace_chunks(chunks)
        temporary.close()
        gc.collect()
        started = perf_counter()
        shutil.rmtree(target)
        removals.append((perf_counter() - started) * 1_000)
    result["P7_expiry_rmtree_ms"] = percentiles(removals)
    shutil.rmtree(directory, ignore_errors=True)
    return result


# --- child-process cases (P5, P9, P12, P13) ----------


def child_cold(backend: str, path: Path, dim: int, count: int) -> dict:
    _, embedder, _ = workload(dim, count)
    started = perf_counter()
    store = open_store(backend, path, embedder)
    opened = perf_counter()
    store.query(QUESTIONS[0], top_k=12)
    finished = perf_counter()
    store.close()
    return {
        "open_verify_ms": (opened - started) * 1_000,
        "first_query_ms": (finished - opened) * 1_000,
        "P5_total_ms": (finished - started) * 1_000,
    }


def child_memory(
    backend: str, dim: int, count: int, workdir: Path, interface: str = "list"
) -> dict:
    """P9 for one interface. The embedder fixture is built (and kept live) before the baseline."""
    chunks, base, _ = workload(dim, count)
    embedder = base if interface == "list" else interface_embedder(base, interface)
    gc.collect()
    inherited = legacy_peak_mb()
    peak_before, _ = memory_mb()
    reset = reset_peak()
    _, baseline = memory_mb()
    directory = workdir / f"memory-{backend}-{dim}-{os.getpid()}"
    store = open_store(backend, directory / "index.sqlite3", embedder)
    store.replace_chunks(chunks)
    for index in range(200):
        store.query(QUESTIONS[index % len(QUESTIONS)], top_k=12)
    peak, _ = memory_mb()
    legacy = legacy_peak_mb()
    store.close()
    shutil.rmtree(directory, ignore_errors=True)
    return {
        "P9_peak_delta_mb": peak - baseline,
        "interface": interface,
        **_memory_attribution(baseline, peak, peak_before, reset, inherited, legacy),
    }


CONTROL_KINDS = ("numpy", "sqlite", "sqlcipher")


def child_memory_control(kind: str, mib: int, workdir: Path) -> dict:
    """Positive control for the P9/P12 metric: allocate ``mib`` MiB natively after the baseline.

    ``numpy`` touches an ndarray; ``sqlite`` and ``sqlcipher`` write blobs through a page cache
    large enough to hold them (the SQLCipher case through a keyed file, so codec buffers are
    included). The allocation is released before the peak is read, as in P9, so only the peak
    can show it. A metric that misses native allocations, or reports an inherited peak, fails.
    """
    gc.collect()
    inherited = legacy_peak_mb()
    peak_before, _ = memory_mb()
    reset = reset_peak()
    _, baseline = memory_mb()
    size = mib * 2**20
    if kind == "numpy":
        block: np.ndarray = np.ones(size // 8, dtype=np.float64)
        touched = float(block[:: 4096 // 8].sum())
        del block
    elif kind in ("sqlite", "sqlcipher"):
        directory = workdir / f"control-{kind}-{os.getpid()}"
        directory.mkdir(parents=True, exist_ok=True)
        if kind == "sqlcipher":
            from sqlcipher3 import dbapi2 as driver
        else:
            driver = sqlite3
        connection = driver.connect(str(directory / "control.sqlite3"))
        if kind == "sqlcipher":
            connection.execute(f"PRAGMA key = \"x'{KEY.hex()}'\"")
        connection.execute(f"PRAGMA cache_size = -{2 * mib * 1024}")
        connection.execute("CREATE TABLE blobs (data BLOB)")
        chunk = 2**20
        connection.executemany(
            "INSERT INTO blobs VALUES (randomblob(?))", [(chunk,)] * (size // chunk)
        )
        connection.commit()
        touched = float(connection.execute("SELECT count(*) FROM blobs").fetchone()[0])
        connection.close()
        shutil.rmtree(directory, ignore_errors=True)
    else:
        raise ValueError(f"Unknown control kind {kind!r}.")
    gc.collect()
    peak, _ = memory_mb()
    legacy = legacy_peak_mb()
    return {
        "kind": kind,
        "allocated_mb": mib,
        "peak_delta_mb": round(peak - baseline, 1),
        "touched": touched,
        **_memory_attribution(baseline, peak, peak_before, reset, inherited, legacy),
    }


def _memory_attribution(
    baseline: float,
    peak: float,
    peak_before: float,
    reset: bool,
    inherited: float | None,
    legacy: float | None,
) -> dict[str, object]:
    """How a peak delta was measured, so a P9 or P12 figure can be audited (SEC-2 S3)."""
    return {
        "baseline_mb": round(baseline, 1),
        "peak_mb": round(peak, 1),
        "peak_before_baseline_mb": round(peak_before, 1),
        "peak_reset_at_baseline": reset,
        "legacy_ru_maxrss_at_baseline_mb": None if inherited is None else round(inherited, 1),
        "legacy_ru_maxrss_delta_mb": None if legacy is None else round(legacy - baseline, 1),
        "peak_source": "VmHWM" if sys.platform == "linux" else "PeakWorkingSetSize",
    }


def child_many(dim: int, count: int, chunks_per_index: int, workdir: Path) -> dict:
    """C2/P12: peak working-set increase with ``count`` full indexes under the default ceiling."""
    chunks, embedder, _ = workload(dim, chunks_per_index)
    source = workdir / f"many-source-{dim}-{chunks_per_index}" / "index.sqlite3"
    if not source.exists():
        builder = open_store("sqlite", source, embedder)
        builder.replace_chunks(chunks)
        builder.close()
    copies = []
    for index in range(count):
        target = workdir / f"many-{dim}-{os.getpid()}-{index}.sqlite3"
        shutil.copyfile(source, target)
        copies.append(target)
    del chunks
    gc.collect()
    inherited = legacy_peak_mb()
    peak_before, _ = memory_mb()
    reset = reset_peak()
    _, baseline = memory_mb()
    cache = VectorCache(DEFAULT_CEILING_MB)
    stores = [open_store("sqlite", path, embedder, cache) for path in copies]
    for _ in range(2):
        for store in stores:
            store.query(QUESTIONS[0], top_k=12)
    peak, _ = memory_mb()
    legacy = legacy_peak_mb()
    stats = cache.stats()
    for store in stores:
        store.close()
    for path in copies:
        path.unlink()
    return {
        "peak_delta_mb": peak - baseline,
        **_memory_attribution(baseline, peak, peak_before, reset, inherited, legacy),
        "cache_peak_mb": stats["peak_bytes"] / 2**20,
        "ceiling_mb": DEFAULT_CEILING_MB,
        "evictions": stats["evictions"],
        "admission_rejected": stats["admission_rejected"],
    }


def _generations(count: int, embedder: _LookupEmbedder) -> list[list[DocumentChunk]]:
    generations = []
    for generation in range(8):
        generations.append(
            [
                DocumentChunk(
                    id=f"g{generation}-{chunk.id}",
                    text=chunk.text,
                    metadata={**chunk.metadata, "generation": generation},
                )
                for chunk in make_chunks(count, SEED + generation)
            ]
        )
        for chunk in generations[-1]:
            if chunk.text not in embedder.table:
                embedder.table[chunk.text] = embedder.fallback(chunk.text)
    return generations


def child_replace(backend: str, dim: int, count: int, interface: str, workdir: Path) -> dict:
    """End-to-end replacement (embedder call, conversion, validation, write, commit) per interface.

    Unlike P6 the embedder call is included; it is a lookup, so the difference between
    interfaces is the conversion work. Alone in a fresh process, no concurrent readers.
    """
    _, base, _ = workload(dim, count)
    generations = _generations(count, base)
    embedder = interface_embedder(base, interface)
    path = workdir / f"replace-{backend}-{dim}-{interface}-{os.getpid()}" / "index.sqlite3"
    store = open_store(backend, path, embedder)
    store.replace_chunks(generations[0])
    samples = []
    for round_ in range(1, 9):
        started = perf_counter()
        store.replace_chunks(generations[round_ % len(generations)])
        samples.append((perf_counter() - started) * 1_000)
    store.close()
    return {"replace_ms": percentiles(samples), "interface": interface}


def child_concurrency(
    backend: str, dim: int, count: int, seconds: float, workdir: Path, interface: str = "list"
) -> dict:
    """C4/P13: 8 query threads over 4 indexes; one index is replaced every 500 ms."""
    _, base, _ = workload(dim, count)
    generations = _generations(count, base)
    embedder = interface_embedder(base, interface)
    cache = VectorCache(DEFAULT_CEILING_MB)
    writers, readers = [], []
    for index in range(4):
        path = workdir / f"concurrency-{backend}-{dim}-{index}-{os.getpid()}" / "index.sqlite3"
        writer = open_store(backend, path, embedder, cache)
        writer.replace_chunks(generations[0])
        writers.append(writer)
        readers.append(open_store(backend, path, embedder, cache))
    stop = threading.Event()
    lock = threading.Lock()
    other: list[float] = []
    replaced: list[float] = []
    errors: list[str] = []
    mixed = {"count": 0}

    def query_loop(thread: int) -> None:
        step = 0
        while not stop.is_set():
            index = (thread + step) % 4
            started = perf_counter()
            try:
                rows = readers[index].query(QUESTIONS[step % len(QUESTIONS)], top_k=12)
            except DocumentIndexError as exc:
                with lock:
                    errors.append(exc.category)
                step += 1
                continue
            elapsed = (perf_counter() - started) * 1_000
            seen = {chunk.metadata["generation"] for chunk in rows}
            with lock:
                (replaced if index == 0 else other).append(elapsed)
                if len(seen) > 1:
                    mixed["count"] += 1
            step += 1

    replacements = {"count": 0}

    def replace_loop() -> None:
        generation = 1
        while not stop.is_set():
            writers[0].replace_chunks(generations[generation % len(generations)])
            generation += 1
            replacements["count"] += 1
            time.sleep(0.5)

    threads = [threading.Thread(target=query_loop, args=(thread,)) for thread in range(8)]
    threads.append(threading.Thread(target=replace_loop))
    for thread in threads:
        thread.start()
    time.sleep(seconds)
    stop.set()
    for thread in threads:
        thread.join()
    for store in writers + readers:
        store.close()
    return {
        "P13_other_indexes_ms": percentiles(other) if other else None,
        "replaced_index_ms_including_lock_wait": percentiles(replaced) if replaced else None,
        "errors": len(errors),
        "mixed_results": mixed["count"],
        "interface": interface,
        "replacements": replacements["count"],
    }


def _child(workdir: Path, *args: str) -> dict:
    completed = run_offline_python(
        [sys.executable, "-m", "scripts.document_index_benchmark", str(workdir), *args],
        capture_output=True,
    )
    if completed.returncode:
        raise RuntimeError(f"benchmark child {args[0]} failed: {completed.stderr[-1500:]}")
    result: dict = json.loads(completed.stdout.strip().splitlines()[-1])
    return result


# --- orchestration and verdicts ----------


def environment() -> dict[str, object]:
    def version(package: str) -> str:
        try:
            return metadata.version(package)
        except metadata.PackageNotFoundError:
            return "unavailable"

    try:
        from sqlcipher3 import dbapi2 as sqlcipher

        connection = sqlcipher.connect(":memory:")
        cipher = str(connection.execute("PRAGMA cipher_version").fetchone()[0])
        connection.close()
    except Exception:  # pragma: no cover - SQLCipher is in the lock
        cipher = "unavailable"
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "logical_cpus": os.cpu_count(),
        "numpy": version("numpy"),
        "sqlite": sqlite3.sqlite_version,
        "sqlcipher": cipher,
        "seed": SEED,
    }


def run_group(workdir: Path, *, quick: bool) -> dict:
    profile = QUICK if quick else STANDARD
    largest = profile.largest
    report: dict[str, Any] = {
        "mode": "quick" if quick else "standard",
        "environment": environment(),
        "in_process": {},
        "cold": {},
        "memory": {},
        "memory_attribution": {},
        "many": {},
        "concurrency": {},
    }
    for dim in profile.dims:
        for count in profile.chunk_counts:
            for backend in BACKENDS:
                report["in_process"][f"{backend}/{dim}/{count}"] = in_process(
                    backend, dim, count, workdir, profile
                )
        chunks, embedder, _ = workload(dim, largest)
        for backend in BACKENDS:
            location = workdir / f"cold-{backend}-{dim}" / "index.sqlite3"
            shutil.rmtree(location.parent, ignore_errors=True)
            builder = open_store(backend, location, embedder)
            builder.replace_chunks(chunks)
            builder.close()
            gc.collect()
            samples = [
                _child(workdir, "cold", backend, str(location), str(dim), str(largest))
                for _ in range(profile.cold_runs)
            ]
            report["cold"][f"{backend}/{dim}"] = {
                key: percentiles([sample[key] for sample in samples]) for key in samples[0]
            }
            runs = [
                _child(workdir, "memory", backend, str(dim), str(largest))
                for _ in range(profile.memory_runs)
            ]
            peaks = [run["P9_peak_delta_mb"] for run in runs]
            report["memory"][f"{backend}/{dim}"] = round(statistics.median(peaks), 1)
            report["memory_attribution"][f"{backend}/{dim}"] = runs
            for interface in ("list", "array", "array-cached"):
                key = f"{backend}/{dim}" if interface == "list" else f"{backend}/{dim}/{interface}"
                report["concurrency"][key] = _child(
                    workdir,
                    "concurrency",
                    backend,
                    str(dim),
                    str(largest),
                    str(profile.concurrency_seconds),
                    interface,
                )
        for count in profile.many_counts:
            report["many"][f"{dim}/{count}"] = _child(
                workdir, "many", str(dim), str(count), str(largest)
            )
    report["verdicts"] = [] if quick else verdicts(report, profile)
    return report


def p13_matrix(workdir: Path, args: list[str]) -> dict:
    """Matched, interleaved P13 and replacement rounds across interfaces (never a gate).

    ``p13-matrix ROUNDS SECONDS DIMS BACKENDS INTERFACES [replace|no-replace]`` with
    comma-separated lists, e.g. ``p13-matrix 4 8 384,1024 sqlite,sqlite-keyed list,array``.
    Each child's result is appended to ``WORKDIR/p13-matrix.jsonl`` as it finishes, so an
    interrupted run keeps its completed cases.
    Every round runs every case once, each in a fresh child process, in an order rotated by one
    case per round, so drift on the machine spreads evenly across cases. Run it on a quiet machine
    on AC power with nothing else running; a loaded machine's figures are not P13 evidence.
    """
    rounds, seconds = int(args[0]), args[1]
    dims, backends, interfaces = (value.split(",") for value in args[2:5])
    with_replace = (args[5] if len(args) > 5 else "replace") == "replace"
    log = workdir / "p13-matrix.jsonl"
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    def record(round_: int, case: str, kind: str, result: dict) -> dict:
        with log.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"run": run_id, "round": round_, "case": case, "kind": kind, **result})
                + "\n"
            )
        return result

    cases = [(b, d, i) for d in dims for b in backends for i in interfaces]
    results: dict[str, dict[str, list]] = {
        f"{b}/{d}/{i}": {"p13": [], "replace": []} for b, d, i in cases
    }
    for round_ in range(rounds):
        offset = round_ % len(cases)
        for backend, dim, interface in cases[offset:] + cases[:offset]:
            key = f"{backend}/{dim}/{interface}"
            before = host_sample()
            concurrency = _child(
                workdir, "concurrency", backend, dim, str(MAX_CHUNKS), seconds, interface
            )
            concurrency.update(host_before=before, host_after=host_sample())
            results[key]["p13"].append(record(round_, key, "p13", concurrency))
            if with_replace:
                replaced = _child(workdir, "replace", backend, dim, str(MAX_CHUNKS), interface)
                results[key]["replace"].append(record(round_, key, "replace", replaced))
    summary = {}
    for key, runs in results.items():
        p95s = [(run["P13_other_indexes_ms"] or {}).get("p95", float("inf")) for run in runs["p13"]]
        summary[key] = {
            "p13_other_p95_ms_per_round": p95s,
            "p13_other_p95_ms_median": round(statistics.median(p95s), 2),
            "p13_other_p95_ms_max": round(max(p95s), 2),
            "errors": sum(run["errors"] for run in runs["p13"]),
            "mixed_results": sum(run["mixed_results"] for run in runs["p13"]),
            "replacements": [run["replacements"] for run in runs["p13"]],
        }
        if runs["replace"]:
            summary[key]["replace_p50_ms_median"] = round(
                statistics.median(run["replace_ms"]["p50"] for run in runs["replace"]), 1
            )
            summary[key]["replace_p95_ms_median"] = round(
                statistics.median(run["replace_ms"]["p95"] for run in runs["replace"]), 1
            )
    return {"environment": environment(), "rounds": rounds, "summary": summary, "raw": results}


def host_sample() -> dict[str, object]:
    """Contention evidence around a child: load averages and, on Linux, ``/proc/stat`` CPU ticks.

    The ticks are ``user nice system idle iowait irq softirq steal guest guest_nice``; the change
    across a child shows how busy the host was and how much CPU the hypervisor took (steal).
    """
    sample: dict[str, object] = {"time": time.time()}
    if hasattr(os, "getloadavg"):
        sample["loadavg"] = [round(value, 2) for value in os.getloadavg()]
    try:
        first = Path("/proc/stat").read_text(encoding="ascii").splitlines()[0].split()
    except OSError:
        return sample
    sample["cpu_ticks"] = [int(value) for value in first[1:]]
    return sample


def p9_matrix(workdir: Path, args: list[str]) -> dict:
    """P9 per interface, in rotated rounds, with the native positive controls (never a gate).

    ``p9-matrix ROUNDS DIMS BACKENDS INTERFACES``, e.g.
    ``p9-matrix 3 384,1024 sqlite,sqlite-keyed list,array,array-cached,array-bound``. Every run is
    a fresh child appended to ``WORKDIR/p9-matrix.jsonl``. Every individual run is compared with the
    limit (amendment A1-M): a passing median does not hide an exceedance.
    """
    rounds = int(args[0])
    dims, backends, interfaces = (value.split(",") for value in args[1:4])
    log = workdir / "p9-matrix.jsonl"
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    cases = [(b, d, i) for d in dims for b in backends for i in interfaces]
    results: dict[str, list[dict]] = {f"{b}/{d}/{i}": [] for b, d, i in cases}
    for round_ in range(rounds):
        offset = round_ % len(cases)
        for backend, dim, interface in cases[offset:] + cases[:offset]:
            key = f"{backend}/{dim}/{interface}"
            before = host_sample()
            run = _child(workdir, "memory", backend, dim, str(MAX_CHUNKS), interface)
            run.update(host_before=before, host_after=host_sample())
            with log.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps({"run": run_id, "round": round_, "case": key, **run}) + "\n"
                )
            results[key].append(run)
    controls = {kind: _child(workdir, "memory-control", kind, "64") for kind in CONTROL_KINDS}
    for control in controls.values():
        # 64 MiB allocated after the baseline must show up (within allocator slack) in the peak.
        control["detected"] = 51.2 <= control["peak_delta_mb"] <= 192 and control["touched"] > 0
    summary = {}
    for key, runs in results.items():
        limit = CHROMA_S0_PEAK_MB[int(key.split("/")[1])]
        peaks = [round(run["P9_peak_delta_mb"], 3) for run in runs]
        summary[key] = {
            "peaks_mb": peaks,
            "median_mb": round(statistics.median(peaks), 3),
            "limit_mb": limit,
            "exceedances": sum(peak > limit for peak in peaks),
            "peak_source": runs[0]["peak_source"],
            "peak_reset_at_baseline": all(run["peak_reset_at_baseline"] for run in runs),
        }
    return {
        "environment": environment(),
        "rounds": rounds,
        "summary": summary,
        "controls": controls,
        "raw": results,
    }


def _row(check: str, case: str, value: object, threshold: str, passed: bool) -> dict:
    return {
        "check": check,
        "case": case,
        "value": value,
        "threshold": threshold,
        "verdict": "pass" if passed else "MISS",
    }


def verdicts(report: dict, profile: _Profile) -> list[dict]:
    """The contract section 10 thresholds, judged at the supported maximum (5,000 chunks)."""
    rows: list[dict] = []
    largest = profile.largest
    for dim in profile.dims:
        for backend in BACKENDS:
            case = f"{backend}/{dim}/{largest}"
            data = report["in_process"][case]
            p1 = 3.0 if dim == 384 else 5.0
            rows.append(
                _row(
                    "P1",
                    case,
                    data["P1_query_ms"]["p95"],
                    f"p95 <= {p1}",
                    data["P1_query_ms"]["p95"] <= p1,
                )
            )
            rows.append(
                _row(
                    "P2",
                    case,
                    data["P2_filtered_ms"]["p95"],
                    "p95 <= 5",
                    data["P2_filtered_ms"]["p95"] <= 5.0,
                )
            )
            chroma_dense = CHROMA_S0_DENSE_P95_MS[dim]
            rows.append(
                _row(
                    "P3",
                    case,
                    data["P3_dense_ms"]["p95"],
                    f"p95 <= 5 and <= Chroma S0 {chroma_dense}",
                    data["P3_dense_ms"]["p95"] <= min(5.0, chroma_dense),
                )
            )
            chroma_hybrid = CHROMA_S0_HYBRID_P95_MS[dim]
            rows.append(
                _row(
                    "P4",
                    case,
                    data["P4_hybrid_ms"]["p95"],
                    f"p95 <= Chroma S0 {chroma_hybrid}",
                    data["P4_hybrid_ms"]["p95"] <= chroma_hybrid,
                )
            )
            cold = report["cold"][f"{backend}/{dim}"]["P5_total_ms"]["p95"]
            p5 = 1_000.0 if backend == "sqlite-keyed" else 500.0
            rows.append(_row("P5", case, cold, f"p95 <= {p5:g}", cold <= p5))
            replace = data["P6_replace_ms"]["p95"]
            gated = backend == "sqlite-keyed" and dim == 1024
            rows.append(
                _row(
                    "P6",
                    case,
                    replace,
                    "p95 <= 3000 (gated keyed 1,024-d)",
                    replace <= 3_000.0 or not gated,
                )
            )
            reset = data["P7_reset_ms"]["p95"]
            expiry = data["P7_expiry_rmtree_ms"]["p95"]
            rows.append(
                _row(
                    "P7",
                    case,
                    f"{reset} / {expiry}",
                    "reset <= 2000; expiry <= 1000",
                    reset <= 2_000.0 and expiry <= 1_000.0,
                )
            )
            p8 = data["P8_8x40_ms"]
            need = 2 * CHROMA_S0_THROUGHPUT_QPS
            rows.append(
                _row(
                    "P8",
                    case,
                    f"{p8['p95']} ms; {p8['throughput_qps']} q/s",
                    f"0 errors; p95 <= 25; >= {need:g} q/s",
                    p8["errors"] == 0 and p8["p95"] <= 25.0 and p8["throughput_qps"] >= need,
                )
            )
            peak = report["memory"][f"{backend}/{dim}"]
            chroma_peak = CHROMA_S0_PEAK_MB[dim]
            rows.append(
                _row("P9", case, peak, f"<= Chroma S0 {chroma_peak} MB", peak <= chroma_peak)
            )
            interactive = max(data["P4_hybrid_ms"]["p95"], cold)
            rows.append(
                _row(
                    "P10",
                    case,
                    interactive,
                    f"max(P4, P5) p95 <= {INTERACTIVE_BUDGET_MS:g}",
                    interactive <= INTERACTIVE_BUDGET_MS,
                )
            )
            # Three rows, never merged: the original list workload (regression comparison), the
            # array path (MCP, Streamlit) and the cached array path (the API always caches).
            for suffix, label in (
                ("", "P13 (original list workload)"),
                ("/array", "P13 (array path: MCP, Streamlit)"),
                ("/array-cached", "P13 (cached array path: API)"),
            ):
                concurrency = report["concurrency"][f"{backend}/{dim}{suffix}"]
                other = concurrency["P13_other_indexes_ms"]
                p13 = other["p95"] if other else float("inf")
                rows.append(
                    _row(
                        label,
                        case,
                        f"{p13} ms; {concurrency['errors']} errors; "
                        f"{concurrency['mixed_results']} mixed",
                        "0 errors; 0 mixed; other-index p95 <= 25",
                        concurrency["errors"] == 0
                        and concurrency["mixed_results"] == 0
                        and p13 <= 25.0,
                    )
                )
        single = report["memory"][f"sqlite/{dim}"]
        for count in profile.many_counts:
            many = report["many"][f"{dim}/{count}"]
            bound = DEFAULT_CEILING_MB + single
            rows.append(
                _row(
                    "P12",
                    f"sqlite/{dim}/{count} indexes",
                    round(many["peak_delta_mb"], 1),
                    f"<= ceiling {DEFAULT_CEILING_MB} + P9 {single} MB",
                    many["peak_delta_mb"] <= bound and many["cache_peak_mb"] <= DEFAULT_CEILING_MB,
                )
            )
    return rows


def render(report: dict) -> str:
    lines = [
        f"Document index group ({report['mode']}): "
        + ", ".join(f"{key}={value}" for key, value in report["environment"].items()),
        "",
    ]
    if not report["verdicts"]:
        lines.append("Quick mode: sizes are too small for the section 10 thresholds; no verdicts.")
        return "\n".join(lines)
    lines += ["| Check | Case | Value | Threshold | Verdict |", "|---|---|---|---|---|"]
    for row in report["verdicts"]:
        lines.append(
            f"| {row['check']} | {row['case']} | {row['value']} | {row['threshold']} | "
            f"{row['verdict']} |"
        )
    return "\n".join(lines)


def _main(argv: list[str]) -> int:
    workdir, mode, *args = argv
    root = Path(workdir)
    if mode == "cold":
        output = child_cold(args[0], Path(args[1]), int(args[2]), int(args[3]))
    elif mode == "memory":
        output = child_memory(
            args[0], int(args[1]), int(args[2]), root, args[3] if len(args) > 3 else "list"
        )
    elif mode == "many":
        output = child_many(int(args[0]), int(args[1]), int(args[2]), root)
    elif mode == "concurrency":
        interface = args[4] if len(args) > 4 else "list"
        output = child_concurrency(
            args[0], int(args[1]), int(args[2]), float(args[3]), root, interface
        )
    elif mode == "memory-control":
        output = child_memory_control(args[0], int(args[1]), root)
    elif mode == "replace":
        output = child_replace(args[0], int(args[1]), int(args[2]), args[3], root)
    elif mode == "p13-matrix":
        output = p13_matrix(root, args)
    elif mode == "p9-matrix":
        output = p9_matrix(root, args)
    else:
        raise SystemExit(f"Unknown mode {mode!r}.")
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
