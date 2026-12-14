import sys, tempfile, threading, time
from pathlib import Path
from time import perf_counter
root = Path(sys.argv[1]); sys.path.insert(0, str(root))
dim = int(sys.argv[2]); keyed = sys.argv[3] == "1"
import scripts.document_index_benchmark as b
import src.documents.sqlite_index as m
phase = {"name": "idle"}
def wrap(obj, attr, label, static=False):
    orig = getattr(obj, attr)
    def f(*a, **k):
        prev = phase["name"]; phase["name"] = label
        try: return orig(*a, **k)
        finally: phase["name"] = prev
    setattr(obj, attr, staticmethod(f) if static else f)
wrap(m.SqliteDocumentStore, "_prepare", "prepare")
wrap(m, "normalize_rows", "prepare.normalize")
wrap(m.SqliteDocumentStore, "_write_rows", "write_rows", static=True)
wrap(m, "_digest_row", "write_rows.digest")
wrap(m.SqliteDocumentStore, "_commit", "commit")
gaps = []; stop = threading.Event()
def ticker():
    last = perf_counter()
    while not stop.is_set():
        time.sleep(0.001); now = perf_counter()
        if now - last > 0.015: gaps.append((round((now - last) * 1000, 1), phase["name"]))
        last = now
chunks, emb, _ = b.workload(dim, 5000)
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    store = b.open_store("sqlite-keyed" if keyed else "sqlite", Path(tmp) / "i" / "index.sqlite3", emb)
    store.replace_chunks(chunks)
    t = threading.Thread(target=ticker); t.start()
    for _ in range(3):
        t0 = perf_counter(); store.replace_chunks(chunks); total = (perf_counter() - t0) * 1000
    stop.set(); t.join(); store.close()
agg = {}
for ms, name in gaps: agg.setdefault(name, []).append(ms)
print(f"dim={dim} keyed={keyed} last replace {total:.0f} ms; GIL gaps >15 ms over 3 replacements:")
for name, v in sorted(agg.items()): print(f"  {name:22s} n={len(v):3d} max={max(v):6.1f} total={sum(v):7.1f}")
