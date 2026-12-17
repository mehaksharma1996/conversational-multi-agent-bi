# ruff: noqa: B023
# B023: each closure is defined and fully consumed inside the same loop iteration (timing
# harness), so late binding cannot change what is measured. Preserved S0 evidence, not product code.
"""S0 vector-backend benchmark: ChromaDocumentStore vs throwaway exact SQLite+NumPy prototype.

Usage: python bench.py <repo_root> <workdir> <mode> [args]
modes: main | cold <backend> <dir> <dim> | memory <backend> <dim> <n>
Run from a directory with no .env (chromadb reads one at import).
"""

from __future__ import annotations

import ctypes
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
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from time import perf_counter

REPO, WORK, MODE = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).parent))

import numpy as np  # noqa: E402
from proto import ExactProto  # noqa: E402

from packages.evaluation.fakes import HashingEmbedder  # noqa: E402
from src.documents.chunker import DocumentChunk  # noqa: E402
from src.documents.retriever import DocumentRetriever, RetrievalFilter  # noqa: E402
from src.documents.vector_store import ChromaDocumentStore  # noqa: E402

SEED = 20261211
KEY = bytes(range(32))  # fixed synthetic benchmark key; not a secret
VOCAB = (
    "approval threshold manager review refund exception escalation vendor payment control audit "
    "invoice policy compliance budget variance quarterly revenue churn retention customer segment "
    "region forecast margin discount contract renewal procurement expense travel receipt incident "
    "security response retention schedule archive record finance treasury liquidity covenant "
    "inventory supplier logistics delivery warehouse shipment backlog pricing tier subscription "
    "onboarding training certification governance risk register mitigation owner deadline report"
).split()


class PCM(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def mem() -> tuple[int, int]:
    pcm = PCM()
    pcm.cb = ctypes.sizeof(PCM)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PCM), wintypes.DWORD]
    k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pcm), pcm.cb):
        raise OSError(ctypes.get_last_error())
    return pcm.WorkingSetSize, pcm.PeakWorkingSetSize


class LookupEmbedder:
    """Returns precomputed vectors for known texts (so embedding cost is excluded)."""

    def __init__(self, table: dict[str, list[float]], fallback=None) -> None:
        self.table, self.fallback = table, fallback

    def embed_texts(self, texts):
        return [self.table[t] if t in self.table else self.fallback(t) for t in texts]


def make_chunks(n: int, seed: int) -> list[DocumentChunk]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        words = " ".join(rng.choice(VOCAB) for _ in range(rng.randint(110, 140)))
        out.append(
            DocumentChunk(
                id=f"doc{i % 5}-c{i}",
                text=f"Section {i}. {words.capitalize()}.",
                metadata={
                    "filename": f"file{i % 5}.pdf",
                    "chunk_index": i,
                    "page_number": 1 + i // 10,
                    "document_id": f"doc{i % 5}",
                },
            )
        )
    return out


QUESTIONS = [
    "What approval threshold requires manager review?",
    "How are refund exceptions escalated?",
    "Which vendor payment controls does the audit cover?",
    "What is the quarterly revenue variance by region?",
    "How is customer churn retention reported?",
    "What security incident response deadline applies?",
]


def workload(dim: int, n: int):
    chunks = make_chunks(n, SEED + n + dim)
    if dim == 1024:
        return chunks, HashingEmbedder(), "hashing-1024"
    rng = np.random.default_rng(SEED + n)
    table = {}
    base = rng.standard_normal((n, dim)).astype(np.float32)
    base /= np.linalg.norm(base, axis=1, keepdims=True)
    for c, v in zip(chunks, base, strict=True):
        table[c.text] = v.tolist()
    for j, q in enumerate(QUESTIONS):
        v = base[(j * 997) % n] + 0.6 * rng.standard_normal(dim).astype(np.float32) / np.sqrt(dim)
        table[q] = (v / np.linalg.norm(v)).tolist()

    def fb(text: str) -> list[float]:
        r = np.random.default_rng(abs(hash(text)) % 2**32).standard_normal(dim)
        return (r / np.linalg.norm(r)).tolist()

    return chunks, LookupEmbedder(table, fb), "random-unit-384"


def pct(values: list[float]) -> dict:
    s = sorted(values)
    return {
        "n": len(s),
        "p50": round(statistics.median(s), 4),
        "p95": round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 4),
        "mean": round(statistics.fmean(s), 4),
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


def open_store(backend: str, directory: Path, embedder):
    if backend == "chroma":
        return ChromaDocumentStore(directory, embedder)
    key = KEY if backend == "exact-sqlcipher" else None
    return ExactProto(directory / "index.sqlite3", embedder, key=key, cache=True)


def run_main() -> dict:
    results: dict = {"env": env_info(), "configs": []}
    configs = [(1024, 169), (1024, 1693), (1024, 5000), (384, 5000)]
    reps = int(os.environ.get("BENCH_REPS", "300"))
    for dim, n in configs:
        chunks, embedder, kind = workload(dim, n)
        vectors = embedder.embed_texts([c.text for c in chunks])
        lookup = LookupEmbedder(
            {c.text: v for c, v in zip(chunks, vectors, strict=True)}
            | {q: embedder.embed_texts([q])[0] for q in QUESTIONS},
            embedder.embed_texts if hasattr(embedder, "embed_texts") else None,
        )
        qvecs = [np.asarray(lookup.embed_texts([q])[0], dtype=np.float32) for q in QUESTIONS]
        cfg = {"dim": dim, "chunks": n, "vectors": kind, "backends": {}}
        print(f"== dim={dim} n={n}", flush=True)
        stores = {}
        for backend in ("chroma", "exact-sqlite", "exact-sqlcipher"):
            d = WORK / f"{backend}-{dim}-{n}"
            shutil.rmtree(d, ignore_errors=True)
            store = open_store(backend, d, lookup)
            r: dict = {}
            # ingestion with embeddings precomputed (lookup), first build then replacement
            t0 = perf_counter()
            store.replace_chunks(chunks)
            r["ingest_first_ms"] = round((perf_counter() - t0) * 1000, 1)
            repl = []
            for _ in range(5 if n >= 5000 else 10):
                t0 = perf_counter()
                store.replace_chunks(chunks)
                repl.append((perf_counter() - t0) * 1000)
            r["replace_populated_ms"] = pct(repl)
            store.embedder = embedder if dim == 1024 else lookup
            qi = {"i": 0}

            def nextq():
                qi["i"] = (qi["i"] + 1) % len(QUESTIONS)
                return qi["i"]

            # (1) vector-search boundary: precomputed query vector, k=12, results incl. text+meta
            if backend == "chroma":

                def vec_only():
                    store._collection.query(
                        query_embeddings=[qvecs[nextq()].tolist()], n_results=12
                    )

            else:

                def vec_only():
                    store.fetch(store.search_vector(qvecs[nextq()], 12))

            r["vector_search_k12_warm_ms"] = timeit(vec_only, reps)
            if backend != "chroma":
                r["vector_compute_only_ms"] = timeit(
                    lambda: store.search_vector(qvecs[nextq()], 12), reps
                )
                comp = {
                    "sqlite_read_ms": [],
                    "deserialize_ms": [],
                    "compute_ms": [],
                    "filter_ms": [],
                    "fetch_ms": [],
                }
                store.cache = False
                for _ in range(min(reps, 60)):
                    store.query(QUESTIONS[nextq()], top_k=12)
                    for k in comp:
                        comp[k].append(store.timings[k])
                store.cache = True
                r["components_uncached_ms"] = {k: pct(v) for k, v in comp.items()}

                def uncached():
                    store.cache = False
                    store.query(QUESTIONS[nextq()], top_k=12)
                    store.cache = True

                r["query_uncached_ms"] = timeit(uncached, min(reps, 60), warmup=3)
            # (2) store.query(question) incl. embedding of the question
            r["store_query_k12_warm_ms"] = timeit(
                lambda: store.query(QUESTIONS[nextq()], top_k=12), reps
            )
            # (3) filtered
            r["store_query_filtered_ms"] = timeit(
                lambda: store.query(QUESTIONS[nextq()], top_k=12, where={"filename": "file3.pdf"}),
                reps,
            )
            # (4) full retriever (dense and hybrid), max_distance 0.7, top_k 4
            for hybrid in (False, True):
                retr = DocumentRetriever(store, max_distance=0.7, default_top_k=4, hybrid=hybrid)
                r[f"retrieve_{'hybrid' if hybrid else 'dense'}_ms"] = timeit(
                    lambda retr=retr: retr.retrieve(QUESTIONS[nextq()]), min(reps, 150)
                )
            retr = DocumentRetriever(store, max_distance=0.7, default_top_k=4, hybrid=True)
            r["retrieve_hybrid_page_filter_ms"] = timeit(
                lambda: retr.retrieve(
                    QUESTIONS[nextq()],
                    filters=RetrievalFilter(filename="file2.pdf", page_min=5, page_max=40),
                ),
                min(reps, 100),
            )
            # (5) concurrency: 8 threads x 40 store.query calls
            for threads in (4, 8):
                lat: list[float] = []
                guard = threading.Lock()

                def worker(_):
                    local = []
                    for j in range(40):
                        t0 = perf_counter()
                        store.query(QUESTIONS[j % len(QUESTIONS)], top_k=12)
                        local.append((perf_counter() - t0) * 1000)
                    with guard:
                        lat.extend(local)

                t0 = perf_counter()
                with ThreadPoolExecutor(threads) as pool:
                    list(pool.map(worker, range(threads)))
                wall = perf_counter() - t0
                r[f"concurrent_{threads}x40_ms"] = pct(lat) | {
                    "throughput_qps": round(len(lat) / wall, 1)
                }
            stores[backend] = (store, d)
            cfg["backends"][backend] = r
            print(
                f"  {backend}: vec p50 {r['vector_search_k12_warm_ms']['p50']} ms; "
                f"query p50 {r['store_query_k12_warm_ms']['p50']} ms",
                flush=True,
            )
        # parity: chroma HNSW vs exact, k=12, all questions + 60 stored-vector probes
        probes = list(qvecs) + [
            np.asarray(vectors[(i * 131) % n], dtype=np.float32) for i in range(60)
        ]
        ch, ex = stores["chroma"][0], stores["exact-sqlite"][0]
        id_by_pos = {i: c.id for i, c in enumerate(chunks)}
        overlap4, overlap12, same_order, maxdiff = [], [], 0, 0.0
        for q in probes:
            cres = ch._collection.query(query_embeddings=[q.tolist()], n_results=12)
            cids, cd = cres["ids"][0], cres["distances"][0]
            eh = ex.search_vector(q, 12)
            eids = [id_by_pos[p] for p, _ in eh]
            overlap4.append(len(set(cids[:4]) & set(eids[:4])) / 4)
            overlap12.append(len(set(cids) & set(eids)) / 12)
            same_order += cids == eids
            ed = {id_by_pos[p]: d for p, d in eh}
            for cid, dist in zip(cids, cd, strict=True):
                if cid in ed:
                    maxdiff = max(maxdiff, abs(dist - ed[cid]))
        cfg["parity_chroma_vs_exact"] = {
            "probes": len(probes),
            "mean_overlap_at_4": round(statistics.fmean(overlap4), 4),
            "min_overlap_at_4": min(overlap4),
            "mean_overlap_at_12": round(statistics.fmean(overlap12), 4),
            "identical_top12_order": same_order,
            "max_abs_distance_diff_common": float(f"{maxdiff:.3g}"),
        }
        # deletion (reset) and expiry (close + rmtree), 3 samples each
        for backend, (store, d) in stores.items():
            r = cfg["backends"][backend]
            resets, removals = [], []
            for _i in range(3):
                t0 = perf_counter()
                store.reset()
                resets.append((perf_counter() - t0) * 1000)
                store.replace_chunks(chunks)
            store.close()
            gc.collect()
            for i in range(3):
                dd = WORK / f"expire-{backend}-{dim}-{n}-{i}"
                shutil.rmtree(dd, ignore_errors=True)
                s2 = open_store(backend, dd, lookup)
                s2.replace_chunks(chunks)
                s2.close()
                gc.collect()
                t0 = perf_counter()
                shutil.rmtree(dd)
                removals.append((perf_counter() - t0) * 1000)
            r["reset_populated_ms"] = pct(resets)
            r["expiry_rmtree_ms"] = pct(removals)
            r["on_disk_bytes"] = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        results["configs"].append(cfg)
        (WORK / "partial.json").write_text(json.dumps(results, indent=1))
    return results


def env_info() -> dict:
    import sqlite3
    from importlib.metadata import version

    from sqlcipher3 import dbapi2 as sc

    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": platform.processor(),
        "logical_cpus": os.cpu_count(),
        "numpy": np.__version__,
        "sqlite": sqlite3.sqlite_version,
        "sqlcipher": sc.connect(":memory:").execute("pragma cipher_version").fetchone()[0],
        "chromadb": version("chromadb"),
        "seed": SEED,
    }


def run_cold(backend: str, directory: Path, dim: int, n: int) -> None:
    chunks, embedder, _ = workload(dim, n)
    t0 = perf_counter()
    store = open_store(backend, directory, embedder)
    t1 = perf_counter()
    store.query(QUESTIONS[0], top_k=12)
    t2 = perf_counter()
    store.query(QUESTIONS[1], top_k=12)
    t3 = perf_counter()
    print(
        json.dumps(
            {
                "open_ms": (t1 - t0) * 1000,
                "first_query_ms": (t2 - t1) * 1000,
                "second_query_ms": (t3 - t2) * 1000,
            }
        )
    )


def run_memory(backend: str, dim: int, n: int) -> None:
    chunks, embedder, _ = workload(dim, n)
    vectors = embedder.embed_texts([c.text for c in chunks])
    lookup = LookupEmbedder(
        {c.text: v for c, v in zip(chunks, vectors, strict=True)},
        lambda t: embedder.embed_texts([t])[0],
    )
    del vectors
    gc.collect()
    base_ws, base_peak = mem()
    d = WORK / f"mem-{backend}-{dim}-{n}-{os.getpid()}"
    store = open_store(backend, d, lookup)
    store.replace_chunks(chunks)
    after_ingest = mem()[1]
    for i in range(200):
        store.query(QUESTIONS[i % len(QUESTIONS)], top_k=12)
    ws, peak = mem()
    store.close()
    print(
        json.dumps(
            {
                "baseline_ws_mb": base_ws / 2**20,
                "baseline_peak_mb": base_peak / 2**20,
                "peak_after_ingest_mb": after_ingest / 2**20,
                "peak_after_queries_mb": peak / 2**20,
                "ws_after_queries_mb": ws / 2**20,
            }
        )
    )
    shutil.rmtree(d, ignore_errors=True)


if MODE == "main":
    WORK.mkdir(parents=True, exist_ok=True)
    out = run_main()
    (WORK / "main.json").write_text(json.dumps(out, indent=1))
elif MODE == "cold":
    run_cold(sys.argv[4], Path(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7]))
elif MODE == "memory":
    run_memory(sys.argv[4], int(sys.argv[5]), int(sys.argv[6]))
elif MODE == "orchestrate":
    # cold + memory in fresh subprocesses
    py = sys.executable
    res: dict = {"cold": {}, "memory": {}}
    for dim, n in [(384, 5000), (1024, 5000)]:
        for backend in ("chroma", "exact-sqlite", "exact-sqlcipher"):
            d = WORK / f"cold-{backend}-{dim}-{n}"
            shutil.rmtree(d, ignore_errors=True)
            chunks, embedder, _ = workload(dim, n)
            s = open_store(backend, d, embedder)
            s.replace_chunks(chunks)
            s.close()
            gc.collect()
            samples = []
            for _ in range(int(os.environ.get("COLD_REPS", "10"))):
                p = subprocess.run(
                    [py, __file__, str(REPO), str(WORK), "cold", backend, str(d), str(dim), str(n)],
                    capture_output=True,
                    text=True,
                    cwd=os.getcwd(),
                )
                samples.append(json.loads(p.stdout.strip().splitlines()[-1]))
            res["cold"][f"{backend}-{dim}-{n}"] = {
                k: pct([s[k] for s in samples]) for k in samples[0]
            }
            mems = []
            for _ in range(3):
                p = subprocess.run(
                    [py, __file__, str(REPO), str(WORK), "memory", backend, str(dim), str(n)],
                    capture_output=True,
                    text=True,
                    cwd=os.getcwd(),
                )
                mems.append(json.loads(p.stdout.strip().splitlines()[-1]))
            res["memory"][f"{backend}-{dim}-{n}"] = {
                k: round(statistics.median([m[k] for m in mems]), 1) for k in mems[0]
            } | {
                "peak_delta_mb": round(
                    statistics.median(
                        [m["peak_after_queries_mb"] - m["baseline_ws_mb"] for m in mems]
                    ),
                    1,
                )
            }
            print(
                backend,
                dim,
                n,
                res["cold"][f"{backend}-{dim}-{n}"]["first_query_ms"],
                res["memory"][f"{backend}-{dim}-{n}"],
                flush=True,
            )
    (WORK / "cold_memory.json").write_text(json.dumps(res, indent=1))
