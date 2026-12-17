# ruff: noqa
# Verbatim record of a SEC-2 S3 P13 diagnostic experiment (2026-12-14), kept as run. Not a test,
# not a gate; see ../array-interface-2026-12-14.md for how it was invoked and what it showed.
import sys, threading, time
from pathlib import Path

sys.path.insert(0, sys.argv[2])
import scripts.document_index_benchmark as b

D = Path(sys.argv[1])
readers = int(sys.argv[3])
_, base, _ = b.workload(1024, 5000)
gens = b._generations(5000, base)
emb = b.interface_embedder(base, "array")
cache = b.VectorCache(b.DEFAULT_CEILING_MB)
A = b.open_store("sqlite-keyed", D / f"a{readers}" / "i.sqlite3", emb, cache)
A.replace_chunks(gens[0])
others = []
for i in range(3):
    s = b.open_store("sqlite-keyed", D / f"b{readers}-{i}" / "i.sqlite3", emb, cache)
    s.replace_chunks(gens[0])
    s.query(b.QUESTIONS[0], top_k=12)
    others.append(s)
stop = threading.Event()
lat = []
lock = threading.Lock()


def rd(t):
    k = 0
    while not stop.is_set():
        s = others[(t + k) % 3]
        t0 = time.perf_counter()
        s.query(b.QUESTIONS[k % 6], top_k=12)
        e = (time.perf_counter() - t0) * 1000
        with lock:
            lat.append(e)
        k += 1


def wr():
    g = 1
    while not stop.is_set():
        A.replace_chunks(gens[g % 8])
        g += 1
        time.sleep(0.5)


ts = [threading.Thread(target=rd, args=(t,)) for t in range(readers)] + [
    threading.Thread(target=wr)
]
[t.start() for t in ts]
time.sleep(8)
stop.set()
[t.join() for t in ts]
lat.sort()
p = lambda q: round(lat[int(q * (len(lat) - 1))], 2)
print(
    f"readers={readers} n={len(lat)} p50={p(0.5)} p95={p(0.95)} p99={p(0.99)} max={round(lat[-1], 1)} over25={sum(x > 25 for x in lat)}"
)
