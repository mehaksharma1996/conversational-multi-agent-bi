"""SEC-2 S2 bounded profiling of P13 (concurrency with replacement) and P12 (many open indexes).

Usage: python prof.py <repo> <work> <mode> [args]
Modes: phases | p13 <experiment> | p12 <count> <variant>
Synthetic data only; fixed seed; no network.
"""

from __future__ import annotations

import cProfile
import gc
import io
import json
import os
import pstats
import random
import shutil
import statistics
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from time import perf_counter

REPO, WORK, MODE = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402

from src.documents.chunker import DocumentChunk  # noqa: E402
from src.documents.index_types import DocumentIndexError  # noqa: E402
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache  # noqa: E402

SEED = 20261213
DIM, N = 384, 5000
VOCAB = (
    "approval threshold manager review refund exception escalation vendor payment control audit "
    "invoice policy compliance budget variance quarterly revenue churn retention customer segment"
).split()
QUESTIONS = [f"question {i}" for i in range(6)]


def ws_mb() -> tuple[float, float]:
    import ctypes
    from ctypes import wintypes

    class PCM(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            *[(f"f{i}", ctypes.c_size_t) for i in range(6)],
        ]

    pcm = PCM()
    pcm.cb = ctypes.sizeof(PCM)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PCM), wintypes.DWORD]
    k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pcm), pcm.cb)
    return pcm.PeakWorkingSetSize / 2**20, pcm.WorkingSetSize / 2**20


class Lookup:
    def __init__(self, table: dict) -> None:
        self.table = table

    def embed_texts(self, texts):
        return [self.table[t] for t in texts]


def make_chunks(n: int, seed: int, tag: int | None = None) -> list[DocumentChunk]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        meta: dict = {"filename": f"file{i % 5}.pdf", "chunk_index": i, "page_number": 1 + i // 10}
        if tag is not None:
            meta["generation"] = tag
        out.append(
            DocumentChunk(
                id=f"g{tag}-c{i}",
                text=f"Section {i}. " + " ".join(rng.choice(VOCAB) for _ in range(120)),
                metadata=meta,
            )
        )
    return out


def embedder_for(generations: list[list[DocumentChunk]]) -> Lookup:
    rng = np.random.default_rng(SEED)
    table: dict = {}
    for chunks in generations:
        for c in chunks:
            if c.text not in table:
                v = rng.standard_normal(DIM)
                table[c.text] = (v / np.linalg.norm(v)).tolist()
    for q in QUESTIONS:
        v = rng.standard_normal(DIM)
        table[q] = (v / np.linalg.norm(v)).tolist()
    return Lookup(table)


def pct(values: list[float]) -> dict:
    s = sorted(values)
    if not s:
        return {"n": 0}
    return {
        "n": len(s),
        "p50": round(statistics.median(s), 2),
        "p95": round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 2),
        "max": round(s[-1], 2),
    }


def store(path: Path, emb, cache: VectorCache, key: bytes | None = None) -> SqliteDocumentStore:
    return SqliteDocumentStore(
        path, emb, scope="bench/ws", embedding_model="bench", encryption_key=key, cache=cache
    )


# --- phases: where does one replacement and one cache load spend time? ----------------------------


def run_phases(keyed: bool) -> None:
    key = bytes(range(32)) if keyed else None
    gens = [make_chunks(N, SEED + g, g) for g in range(2)]
    emb = embedder_for(gens)
    d = WORK / f"phases-{int(keyed)}"
    shutil.rmtree(d, ignore_errors=True)
    cache = VectorCache(256)
    s = store(d / "index.sqlite3", emb, cache, key)
    s.replace_chunks(gens[0])
    s.query(QUESTIONS[0], top_k=12)
    out = {}
    prof = cProfile.Profile()
    t0 = perf_counter()
    prof.enable()
    s.replace_chunks(gens[1])
    prof.disable()
    out["replace_ms"] = round((perf_counter() - t0) * 1000, 1)
    t0 = perf_counter()
    prof2 = cProfile.Profile()
    prof2.enable()
    s.query(QUESTIONS[0], top_k=12)  # cold: cache load
    prof2.disable()
    out["load_query_ms"] = round((perf_counter() - t0) * 1000, 1)
    t0 = perf_counter()
    for _ in range(50):
        s.query(QUESTIONS[1], top_k=12)
    out["warm_query_ms"] = round((perf_counter() - t0) * 1000 / 50, 2)
    for name, p in (("replace", prof), ("load", prof2)):
        buf = io.StringIO()
        pstats.Stats(p, stream=buf).sort_stats("tottime").print_stats(14)
        out[f"{name}_top_tottime"] = [
            line.strip() for line in buf.getvalue().splitlines() if line.strip()[:1].isdigit()
        ][:14]
    s.close()
    print(json.dumps(out, indent=1))


# --- P13 experiments ------------------------------------------------------------------------------


class TimedLock:
    """Wraps the cache lock to record how long callers wait to acquire it."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.waits: list[float] = []
        self.holds: list[float] = []
        self._t = threading.local()

    def acquire(self, *a, **k):
        t0 = perf_counter()
        r = self.inner.acquire(*a, **k)
        self.waits.append((perf_counter() - t0) * 1000)
        self._t.start = perf_counter()
        return r

    def release(self):
        start = getattr(self._t, "start", None)
        if start is not None:
            self.holds.append((perf_counter() - start) * 1000)
        return self.inner.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
        return False


def run_p13(experiment: str) -> None:
    keyed = experiment.endswith("-keyed")
    exp = experiment.removesuffix("-keyed")
    key = bytes(range(32)) if keyed else None
    gens = [make_chunks(N, SEED + g, g) for g in range(4)]
    emb = embedder_for(gens)
    cache = VectorCache(256)
    timed = None
    if exp == "locktimed":
        timed = TimedLock(cache._lock)
        cache._lock = timed  # type: ignore[assignment]
    if exp == "switch":
        sys.setswitchinterval(0.0005)
    writers, readers = [], []
    for i in range(4):
        d = WORK / f"p13-{experiment}-{i}-{os.getpid()}"
        shutil.rmtree(d, ignore_errors=True)
        w = store(d / "index.sqlite3", emb, cache, key)
        w.replace_chunks(gens[0])
        writers.append(w)
        readers.append(store(d / "index.sqlite3", emb, cache, key))
    for r in readers:
        r.query(QUESTIONS[0], top_k=12)
    stop = threading.Event()
    lock = threading.Lock()
    other: list[float] = []
    on_replaced: list[float] = []
    errors: list[str] = []
    mixed = 0
    writer_ms: list[float] = []
    query_index0 = exp not in {"writer-only", "none", "hog"}

    def query_loop(t: int) -> None:
        nonlocal mixed
        j = 0
        while not stop.is_set():
            index = (t + j) % 4
            j += 1
            if index == 0 and not query_index0:
                continue
            t0 = perf_counter()
            try:
                rows = readers[index].query(QUESTIONS[j % 6], top_k=12)
            except DocumentIndexError as exc:
                with lock:
                    errors.append(exc.category)
                continue
            el = (perf_counter() - t0) * 1000
            gens_seen = {c.metadata.get("generation") for c in rows}
            with lock:
                (on_replaced if index == 0 else other).append(el)
                if len(gens_seen) > 1:
                    mixed += 1

    hog_ms = float(os.environ.get("HOG_MS", "250"))

    def writer_loop() -> None:
        g = 1
        while not stop.is_set():
            t0 = perf_counter()
            if exp == "hog":
                end = perf_counter() + hog_ms / 1000
                x = 0
                while perf_counter() < end:
                    x += 1
            elif exp == "reload-only":
                cache.invalidate_path(writers[0]._path_key, "replace")
                writers[0].query(QUESTIONS[0], top_k=12)
            elif exp != "none":
                writers[0].replace_chunks(gens[g % len(gens)])
            writer_ms.append((perf_counter() - t0) * 1000)
            g += 1
            time.sleep(0.5)

    threads = [threading.Thread(target=query_loop, args=(t,)) for t in range(8)]
    threads.append(threading.Thread(target=writer_loop))
    for th in threads:
        th.start()
    time.sleep(float(os.environ.get("SECONDS", "8")))
    stop.set()
    for th in threads:
        th.join()
    for s in writers + readers:
        s.close()
    stats = cache.stats()
    result = {
        "experiment": experiment,
        "other_indexes_ms": pct(other),
        "replaced_index_ms": pct(on_replaced),
        "writer_op_ms": pct(writer_ms),
        "errors": len(errors),
        "mixed": mixed,
        "loads": stats["loads"],
    }
    if timed is not None:
        result["cache_lock_wait_ms"] = pct(timed.waits)
        result["cache_lock_hold_ms"] = pct(timed.holds)
    print(json.dumps(result))


# --- P12: many open indexes -----------------------------------------------------------------------


def run_p12(count: int, variant: str) -> None:
    """variant: base | smallpagecache | tracemalloc | openonly"""
    gens = [make_chunks(N, SEED, 0)]
    emb = embedder_for(gens)
    source = WORK / "p12-source" / "index.sqlite3"
    if not source.exists():
        b = store(source, emb, VectorCache(256))
        b.replace_chunks(gens[0])
        b.close()
    copies = []
    for i in range(count):
        t = WORK / f"p12-{os.getpid()}-{i}.sqlite3"
        shutil.copyfile(source, t)
        copies.append(t)
    del gens
    if variant == "smallpagecache":
        original = SqliteDocumentStore._configure

        def configure(self, connection):
            original(self, connection)
            connection.execute("PRAGMA cache_size = -256")  # 256 KiB per connection

        SqliteDocumentStore._configure = configure  # type: ignore[method-assign]
    gc.collect()
    if variant == "tracemalloc":
        tracemalloc.start()
    _, baseline = ws_mb()
    cache = VectorCache(256)
    stores = [store(p, emb, cache) for p in copies]
    gc.collect()
    _, after_open = ws_mb()
    if variant != "openonly":
        for _ in range(2):
            for s in stores:
                s.query(QUESTIONS[0], top_k=12)
    peak, current = ws_mb()
    gc.collect()
    _, after_gc = ws_mb()
    stats = cache.stats()
    out = {
        "count": count,
        "variant": variant,
        "peak_delta_mb": round(peak - baseline, 1),
        "open_delta_mb": round(after_open - baseline, 1),
        "current_delta_mb": round(current - baseline, 1),
        "after_gc_delta_mb": round(after_gc - baseline, 1),
        "cache_bytes_in_use_mb": round(stats["bytes_in_use"] / 2**20, 1),
        "cache_peak_mb": round(stats["peak_bytes"] / 2**20, 1),
        "evictions": stats["evictions"],
        "entries": stats["entries"],
    }
    if variant == "tracemalloc":
        cur, pk = tracemalloc.get_traced_memory()
        out["traced_current_mb"] = round(cur / 2**20, 1)
        out["traced_peak_mb"] = round(pk / 2**20, 1)
        snap = tracemalloc.take_snapshot()
        top = snap.statistics("filename")[:6]
        out["traced_top"] = [
            f"{s.size / 2**20:.1f} MB {s.traceback[0].filename[-60:]}" for s in top
        ]
        tracemalloc.stop()
    for s in stores:
        s.close()
    for p in copies:
        p.unlink()
    print(json.dumps(out))


WORK.mkdir(parents=True, exist_ok=True)
if MODE == "phases":
    run_phases(sys.argv[4] == "1")
elif MODE == "p13":
    run_p13(sys.argv[4])
elif MODE == "p12":
    run_p12(int(sys.argv[4]), sys.argv[5])
