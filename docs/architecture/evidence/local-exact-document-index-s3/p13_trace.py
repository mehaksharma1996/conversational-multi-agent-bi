import json, sys, tempfile, threading, time
from pathlib import Path
from time import perf_counter
root = Path(sys.argv[1]); sys.path.insert(0, str(root))
import scripts.document_index_benchmark as b
import src.documents.sqlite_index as m
events = []; T0 = perf_counter()
def mark(kind, **kw): events.append((round((perf_counter() - T0) * 1000, 1), kind, kw))
orig_load = m.SqliteDocumentStore._load
def load(self, meta, key):
    mark("load_start"); r = orig_load(self, meta, key); mark("load_end"); return r
m.SqliteDocumentStore._load = load
orig_replace = m.SqliteDocumentStore.replace_chunks
def replace(self, chunks, *a, **k):
    mark("replace_start"); r = orig_replace(self, chunks, *a, **k); mark("replace_end"); return r
m.SqliteDocumentStore.replace_chunks = replace
orig_query = m.SqliteDocumentStore.query
def query(self, *a, **k):
    t = perf_counter(); r = orig_query(self, *a, **k); ms = (perf_counter() - t) * 1000
    if ms > 50: mark("slow_query", ms=round(ms, 1), path=self._path.parent.name[-14:])
    return r
m.SqliteDocumentStore.query = query
with tempfile.TemporaryDirectory() as tmp:
    out = b.child_concurrency("sqlite", 384, 5000, 6.0, Path(tmp))
print(json.dumps(out)[:120])
for e in events[:400]:
    if e[1] != "slow_query" or "-0-" not in e[2].get("path", ""):
        print(e)
