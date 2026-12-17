# ruff: noqa: B023
# B023: each closure is defined and consumed inside the same loop iteration (timing harness).
"""SEC-2 S1 benchmark: SqliteDocumentStore (plaintext and keyed) against ChromaDocumentStore.

Indicative evidence for contract section 10 (P1-P13, C2-C4); never a CI gate. Chroma is measured
in the same run, on the same machine and workload, so relative thresholds compare like with like.
The repository benchmark group that replaces this script is built in SEC-2 S3.

Usage: python bench_s1.py <repo_root> <workdir> <mode> [args]
modes: main | cold <backend> <file_or_dir> <dim> <n> | memory <backend> <dim> <n>
       | many <dim> <count> | churn | concurrency <keyed>
Run with the dotenv-isolated tooling (chromadb reads a .env at import).
"""

from __future__ import annotations

import gc
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

REPO, WORK, MODE = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402

from packages.evaluation.fakes import HashingEmbedder  # noqa: E402
from src.documents.chunker import DocumentChunk  # noqa: E402
from src.documents.index_types import DocumentIndexError  # noqa: E402
from src.documents.retriever import DocumentRetriever  # noqa: E402
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache  # noqa: E402
from src.documents.vector_store import ChromaDocumentStore  # noqa: E402

SEED = 20261213
KEY = bytes(range(32))  # fixed synthetic benchmark key; not a secret
BACKENDS = ("chroma", "sqlite", "sqlite-keyed")
VOCAB = (
    "approval threshold manager review refund exception escalation vendor payment control audit "
    "invoice policy compliance budget variance quarterly revenue churn retention customer segment "
    "region forecast margin discount contract renewal procurement expense travel receipt incident "
    "security response retention schedule archive record finance treasury liquidity covenant "
    "inventory supplier logistics delivery warehouse shipment backlog pricing tier subscription "
    "onboarding training certification governance risk register mitigation owner deadline report"
).split()
QUESTIONS = [
    "What approval threshold requires manager review?",
    "How are refund exceptions escalated?",
    "Which vendor payment controls does the audit cover?",
    "What is the quarterly revenue variance by region?",
    "How is customer churn retention reported?",
    "What security incident response deadline applies?",
]


def peak_and_current_mb() -> tuple[float, float]:
    if sys.platform == "win32":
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
        k32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PCM),
            wintypes.DWORD,
        ]
        k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pcm), pcm.cb)
        return pcm.PeakWorkingSetSize / 2**20, pcm.WorkingSetSize / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    with open("/proc/self/statm") as handle:
        current = int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    return peak, current


class LookupEmbedder:
    """Precomputed vectors, so embedding cost is excluded from every timing."""

    def __init__(self, table: dict, fallback) -> None:
        self.table, self.fallback = table, fallback

    def embed_texts(self, texts):
        return [self.table[t] if t in self.table else self.fallback(t) for t in texts]


def make_chunks(n: int, seed: int) -> list[DocumentChunk]:
    rng = random.Random(seed)
    return [
        DocumentChunk(
            id=f"doc{i % 5}-c{i}",
            text=f"Section {i}. "
            + " ".join(rng.choice(VOCAB) for _ in range(rng.randint(110, 140)))
            + ".",
            metadata={
                "filename": f"file{i % 5}.pdf",
                "chunk_index": i,
                "page_number": 1 + i // 10,
            },
        )
        for i in range(n)
    ]


def workload(dim: int, n: int):
    chunks = make_chunks(n, SEED + n + dim)
    if dim == 1024:
        hashing = HashingEmbedder()
        vectors = hashing.embed_texts([c.text for c in chunks])
        table = dict(zip([c.text for c in chunks], vectors, strict=True))
        table |= {q: hashing.embed_texts([q])[0] for q in QUESTIONS}
        return chunks, LookupEmbedder(table, lambda t: hashing.embed_texts([t])[0]), "hashing"
    rng = np.random.default_rng(SEED + n)
    base = rng.standard_normal((n, dim))
    base /= np.linalg.norm(base, axis=1, keepdims=True)
    table = {c.text: v.tolist() for c, v in zip(chunks, base, strict=True)}
    for j, q in enumerate(QUESTIONS):
        v = base[(j * 997) % n] + 0.6 * rng.standard_normal(dim) / np.sqrt(dim)
        table[q] = (v / np.linalg.norm(v)).tolist()

    def fallback(text: str) -> list[float]:
        r = np.random.default_rng(abs(hash(text)) % 2**32).standard_normal(dim)
        return (r / np.linalg.norm(r)).tolist()

    return chunks, LookupEmbedder(table, fallback), "random-unit"


def pct(values: list[float]) -> dict:
    s = sorted(values)
    return {
        "n": len(s),
        "p50": round(statistics.median(s), 4),
        "p95": round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 4),
        "max": round(s[-1], 4),
    }


def timeit(fn, repeats: int, warmup: int = 20) -> dict:
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(repeats):
        t0 = perf_counter()
        fn()
        samples.append((perf_counter() - t0) * 1000)
    return pct(samples)


def open_store(backend: str, location: Path, embedder, cache: VectorCache | None = None):
    if backend == "chroma":
        return ChromaDocumentStore(location, embedder)
    return SqliteDocumentStore(
        location / "index.sqlite3" if location.suffix != ".sqlite3" else location,
        embedder,
        scope="bench/ws",
        embedding_model="bench-lookup",
        encryption_key=KEY if backend == "sqlite-keyed" else None,
        cache=cache if cache is not None else VectorCache(256),
    )


def env_info() -> dict:
    import sqlite3
    from importlib.metadata import version

    from sqlcipher3 import dbapi2 as sc

    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": platform.processor() or platform.machine(),
        "logical_cpus": os.cpu_count(),
        "numpy": np.__version__,
        "sqlite": sqlite3.sqlite_version,
        "sqlcipher": sc.connect(":memory:").execute("pragma cipher_version").fetchone()[0],
        "chromadb": version("chromadb"),
        "seed": SEED,
    }


def run_main() -> dict:
    reps = int(os.environ.get("BENCH_REPS", "300"))
    results: dict = {"env": env_info(), "configs": []}
    for dim, n in [(384, 5000), (1024, 5000)]:
        chunks, embedder, kind = workload(dim, n)
        cfg: dict = {"dim": dim, "chunks": n, "vectors": kind, "backends": {}}
        print(f"== dim={dim} n={n}", flush=True)
        for backend in BACKENDS:
            directory = WORK / f"{backend}-{dim}-{n}"
            shutil.rmtree(directory, ignore_errors=True)
            store = open_store(backend, directory, embedder)
            r: dict = {}
            store.replace_chunks(chunks)
            replacements = []
            for _ in range(5):
                t0 = perf_counter()
                store.replace_chunks(chunks)
                replacements.append((perf_counter() - t0) * 1000)
            r["P6_replace_ms"] = pct(replacements)
            turn = {"i": 0}

            def question() -> str:
                turn["i"] = (turn["i"] + 1) % len(QUESTIONS)
                return QUESTIONS[turn["i"]]

            r["P1_query_k12_ms"] = timeit(lambda: store.query(question(), top_k=12), reps)
            r["P2_filtered_ms"] = timeit(
                lambda: store.query(question(), top_k=12, where={"filename": "file3.pdf"}), reps
            )
            for hybrid in (False, True):
                retriever = DocumentRetriever(
                    store, max_distance=0.7, default_top_k=4, hybrid=hybrid
                )
                label = "P4_hybrid_ms" if hybrid else "P3_dense_ms"
                r[label] = timeit(lambda: retriever.retrieve(question()), min(reps, 150))
            latencies: list[float] = []
            guard = threading.Lock()

            def worker(_):
                local = []
                for j in range(40):
                    t0 = perf_counter()
                    store.query(QUESTIONS[j % len(QUESTIONS)], top_k=12)
                    local.append((perf_counter() - t0) * 1000)
                with guard:
                    latencies.extend(local)

            t0 = perf_counter()
            with ThreadPoolExecutor(8) as pool:
                list(pool.map(worker, range(8)))
            wall = perf_counter() - t0
            r["P8_8x40_ms"] = pct(latencies) | {"throughput_qps": round(len(latencies) / wall, 1)}
            resets = []
            for _ in range(3):
                t0 = perf_counter()
                store.reset()
                resets.append((perf_counter() - t0) * 1000)
                store.replace_chunks(chunks)
            r["P7_reset_ms"] = pct(resets)
            store.close()
            gc.collect()
            removals = []
            for i in range(3):
                target = WORK / f"expire-{backend}-{dim}-{i}"
                shutil.rmtree(target, ignore_errors=True)
                temp = open_store(backend, target, embedder)
                temp.replace_chunks(chunks)
                temp.close()
                gc.collect()
                t0 = perf_counter()
                shutil.rmtree(target)
                removals.append((perf_counter() - t0) * 1000)
            r["P7_expiry_rmtree_ms"] = pct(removals)
            cfg["backends"][backend] = r
            print(f"  {backend}: P1 p95 {r['P1_query_k12_ms']['p95']} ms", flush=True)
        results["configs"].append(cfg)
        (WORK / "partial.json").write_text(json.dumps(results, indent=1))
    return results


def run_cold(backend: str, location: Path, dim: int, n: int) -> None:
    _, embedder, _ = workload(dim, n)
    t0 = perf_counter()
    store = open_store(backend, location, embedder)
    t1 = perf_counter()
    store.query(QUESTIONS[0], top_k=12)
    t2 = perf_counter()
    print(
        json.dumps(
            {
                "open_verify_ms": (t1 - t0) * 1000,
                "first_query_ms": (t2 - t1) * 1000,
                "P5_total_ms": (t2 - t0) * 1000,
            }
        )
    )


def run_memory(backend: str, dim: int, n: int) -> None:
    chunks, embedder, _ = workload(dim, n)
    gc.collect()
    _, baseline = peak_and_current_mb()
    directory = WORK / f"mem-{backend}-{dim}-{os.getpid()}"
    store = open_store(backend, directory, embedder)
    store.replace_chunks(chunks)
    for i in range(200):
        store.query(QUESTIONS[i % len(QUESTIONS)], top_k=12)
    peak, _ = peak_and_current_mb()
    store.close()
    shutil.rmtree(directory, ignore_errors=True)
    print(json.dumps({"P9_peak_delta_mb": peak - baseline}))


def run_many(dim: int, count: int) -> None:
    """C2: peak working-set increase with ``count`` maximum-size indexes at the default ceiling."""
    chunks, embedder, _ = workload(dim, 5000)
    source = WORK / f"many-source-{dim}" / "index.sqlite3"
    if not source.exists():
        builder = open_store("sqlite", source, embedder)
        builder.replace_chunks(chunks)
        builder.close()
    copies = []
    for i in range(count):
        target = WORK / f"many-{dim}-{os.getpid()}-{i}.sqlite3"
        shutil.copyfile(source, target)
        copies.append(target)
    del chunks
    gc.collect()
    _, baseline = peak_and_current_mb()
    cache = VectorCache(256)
    stores = [open_store("sqlite", path, embedder, cache) for path in copies]
    for _ in range(2):
        for store in stores:
            store.query(QUESTIONS[0], top_k=12)
    peak, _ = peak_and_current_mb()
    stats = cache.stats()
    for store in stores:
        store.close()
    for path in copies:
        path.unlink()
    print(
        json.dumps(
            {
                "peak_delta_mb": peak - baseline,
                "cache_peak_mb": stats["peak_bytes"] / 2**20,
                "evictions": stats["evictions"],
                "admission_rejected": stats["admission_rejected"],
            }
        )
    )


def run_churn() -> None:
    """C3: round-robin over more maximum-size 1,024-d indexes than the default ceiling holds."""
    chunks, embedder, _ = workload(1024, 5000)
    source = WORK / "churn-source" / "index.sqlite3"
    if not source.exists():
        builder = open_store("sqlite", source, embedder)
        builder.replace_chunks(chunks)
        builder.close()
    cache = VectorCache(256)
    stores = []
    for i in range(16):
        target = WORK / f"churn-{i}.sqlite3"
        shutil.copyfile(source, target)
        stores.append(open_store("sqlite", target, embedder, cache))
    latencies, errors = [], 0
    for round_ in range(5):
        for store in stores:
            t0 = perf_counter()
            try:
                store.query(QUESTIONS[round_ % len(QUESTIONS)], top_k=12)
            except Exception:
                errors += 1
            latencies.append((perf_counter() - t0) * 1000)
    stats = cache.stats()
    for store in stores:
        store.close()
    print(
        json.dumps(
            {
                "C3_round_robin_ms": pct(latencies),
                "errors": errors,
                "evictions": stats["evictions"],
                "entries": stats["entries"],
            }
        )
    )


def run_concurrency(keyed: bool) -> None:
    """C4/P13: 8 query threads over 4 indexes; another thread replaces one index every 500 ms."""
    backend = "sqlite-keyed" if keyed else "sqlite"
    dim, n = 384, 5000
    _, embedder, _ = workload(dim, n)
    generations = [make_chunks(n, SEED + g) for g in range(8)]
    for g, chunks in enumerate(generations):
        generations[g] = [
            DocumentChunk(id=f"g{g}-{c.id}", text=c.text, metadata={**c.metadata, "generation": g})
            for c in chunks
        ]
    cache = VectorCache(256)
    writers, readers = [], []
    for i in range(4):
        directory = WORK / f"conc-{backend}-{i}-{os.getpid()}"
        shutil.rmtree(directory, ignore_errors=True)
        writer = open_store(backend, directory, embedder, cache)
        writer.replace_chunks(generations[0])
        writers.append(writer)
        readers.append(open_store(backend, directory, embedder, cache))
    stop = threading.Event()
    lock = threading.Lock()
    other, replaced, errors, mixed = [], [], [], 0

    def query_loop(thread: int) -> None:
        nonlocal mixed
        j = 0
        while not stop.is_set():
            index = (thread + j) % 4
            t0 = perf_counter()
            try:
                rows = readers[index].query(QUESTIONS[j % len(QUESTIONS)], top_k=12)
            except DocumentIndexError as exc:
                with lock:
                    errors.append(exc.category)
                j += 1
                continue
            elapsed = (perf_counter() - t0) * 1000
            prefixes = {chunk.metadata["generation"] for chunk in rows}
            with lock:
                (replaced if index == 0 else other).append(elapsed)
                if len(prefixes) > 1:
                    mixed += 1
            j += 1

    def replace_loop() -> None:
        g = 1
        while not stop.is_set():
            writers[0].replace_chunks(generations[g % len(generations)])
            g += 1
            time.sleep(0.5)

    threads = [threading.Thread(target=query_loop, args=(t,)) for t in range(8)]
    threads.append(threading.Thread(target=replace_loop))
    for thread in threads:
        thread.start()
    time.sleep(float(os.environ.get("CONC_SECONDS", "10")))
    stop.set()
    for thread in threads:
        thread.join()
    for store in writers + readers:
        store.close()
    print(
        json.dumps(
            {
                "backend": backend,
                "P13_other_indexes_ms": pct(other),
                "replaced_index_ms_including_lock_wait": pct(replaced),
                "errors": errors,
                "mixed_results": mixed,
            }
        )
    )


def orchestrate() -> dict:
    py = sys.executable
    out: dict = {
        "env": env_info(),
        "cold": {},
        "memory": {},
        "many": {},
        "churn": None,
        "concurrency": {},
    }

    def child(*args: str) -> dict:
        completed = subprocess.run(
            [py, __file__, str(REPO), str(WORK), *args],
            capture_output=True,
            text=True,
            cwd=os.getcwd(),
        )
        if completed.returncode:
            raise RuntimeError(completed.stderr[-2000:])
        return json.loads(completed.stdout.strip().splitlines()[-1])

    for dim in (384, 1024):
        chunks, embedder, _ = workload(dim, 5000)
        for backend in BACKENDS:
            location = WORK / f"cold-{backend}-{dim}"
            shutil.rmtree(location, ignore_errors=True)
            store = open_store(backend, location, embedder)
            store.replace_chunks(chunks)
            store.close()
            gc.collect()
            samples = [child("cold", backend, str(location), str(dim), "5000") for _ in range(10)]
            out["cold"][f"{backend}-{dim}"] = {k: pct([s[k] for s in samples]) for k in samples[0]}
            memory = [
                child("memory", backend, str(dim), "5000")["P9_peak_delta_mb"] for _ in range(3)
            ]
            out["memory"][f"{backend}-{dim}"] = round(statistics.median(memory), 1)
            print(
                backend,
                dim,
                out["cold"][f"{backend}-{dim}"]["P5_total_ms"]["p95"],
                out["memory"][f"{backend}-{dim}"],
                flush=True,
            )
    for dim in (384, 1024):
        for count in (1, 8, 32):
            out["many"][f"{dim}-{count}"] = child("many", str(dim), str(count))
            print("many", dim, count, out["many"][f"{dim}-{count}"], flush=True)
    out["churn"] = child("churn")
    for keyed in ("0", "1"):
        out["concurrency"][keyed] = child("concurrency", keyed)
        print("concurrency", out["concurrency"][keyed], flush=True)
    return out


if MODE == "main":
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "main.json").write_text(json.dumps(run_main(), indent=1))
elif MODE == "orchestrate":
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "subprocess.json").write_text(json.dumps(orchestrate(), indent=1))
elif MODE == "cold":
    run_cold(sys.argv[4], Path(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7]))
elif MODE == "memory":
    run_memory(sys.argv[4], int(sys.argv[5]), int(sys.argv[6]))
elif MODE == "many":
    run_many(int(sys.argv[4]), int(sys.argv[5]))
elif MODE == "churn":
    run_churn()
elif MODE == "concurrency":
    run_concurrency(sys.argv[4] == "1")
