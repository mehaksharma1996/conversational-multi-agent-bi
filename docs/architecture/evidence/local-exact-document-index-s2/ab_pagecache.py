"""A/B: PAGE_CACHE_KIB=256 versus SQLite's default (2000 KiB) at 5,000 x 1,024, keyed and plain.

Measures replacement p95 (5 reps, embedding excluded) and 8 threads x 40 warm queries.
Usage: python ab_pagecache.py <repo> <work> <kib> <keyed 0|1>
"""

from __future__ import annotations

import json
import shutil
import statistics
import sys
import threading
from pathlib import Path
from time import perf_counter

REPO, WORK = Path(sys.argv[1]), Path(sys.argv[2])
KIB, KEYED = int(sys.argv[3]), sys.argv[4] == "1"
sys.path.insert(0, str(REPO))

import src.documents.sqlite_index as si  # noqa: E402
from packages.evaluation.fakes import HashingEmbedder  # noqa: E402
from src.documents.chunker import DocumentChunk  # noqa: E402
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache  # noqa: E402

si.PAGE_CACHE_KIB = KIB  # type: ignore[misc]
KEY = bytes(range(32)) if KEYED else None
N = 5000


class Lookup:
    def __init__(self, table: dict) -> None:
        self.table = table

    def embed_texts(self, texts):
        return [self.table[t] for t in texts]


def p95(values: list[float]) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))], 1)


chunks = [
    DocumentChunk(
        id=f"c{i}",
        text=f"Section {i}. " + " ".join(f"word{(i * 7 + j) % 97}" for j in range(120)),
        metadata={"filename": f"file{i % 5}.pdf", "chunk_index": i, "page_number": 1 + i // 10},
    )
    for i in range(N)
]
questions = [f"question about word{j}" for j in range(6)]
hashing = HashingEmbedder()
texts = [c.text for c in chunks] + questions
table = dict(zip(texts, hashing.embed_texts(texts), strict=True))
emb = Lookup(table)
directory = WORK / f"ab-{KIB}-{int(KEYED)}"
shutil.rmtree(directory, ignore_errors=True)
store = SqliteDocumentStore(
    directory / "index.sqlite3",
    emb,
    scope="bench/ws",
    embedding_model="bench",
    encryption_key=KEY,
    cache=VectorCache(256),
)
replace_ms = []
for _ in range(5):
    t0 = perf_counter()
    store.replace_chunks(chunks)
    replace_ms.append((perf_counter() - t0) * 1000)
for q in questions:
    store.query(q, top_k=12)
samples: list[float] = []
lock = threading.Lock()


def worker(t: int) -> None:
    for j in range(40):
        t0 = perf_counter()
        store.query(questions[(t + j) % 6], top_k=12)
        with lock:
            samples.append((perf_counter() - t0) * 1000)


t0 = perf_counter()
threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
for th in threads:
    th.start()
for th in threads:
    th.join()
wall = perf_counter() - t0
store.close()
print(
    json.dumps(
        {
            "kib": KIB,
            "keyed": KEYED,
            "replace_p95_ms": p95(replace_ms),
            "replace_median_ms": round(statistics.median(replace_ms), 1),
            "p8_p95_ms": p95(samples),
            "p8_qps": round(len(samples) / wall, 1),
        }
    )
)
