# ruff: noqa
"""Embedding-cache negative controls C1-C8 (SEC-2 S3). Run from the worktree root with the lock venv:
    python docs/architecture/evidence/local-exact-document-index-s3/mutate_cache.py <python.exe> <absolute worktree path>
Each control edits src/documents/embedding_cache.py, runs the cache tests with -x, and restores the
file (the original SHA-256 is checked). Run it in a disposable copy of the tree when possible."""

import hashlib, json, shutil, subprocess, sys
from pathlib import Path

SRC = Path("src/documents/embedding_cache.py")
original = SRC.read_bytes()
digest = hashlib.sha256(original).hexdigest()
V = sys.argv[1]
W = sys.argv[2]
M = {
    "C1 recency by first occurrence": (
        "        if len(distinct) == len(texts):\n",
        "        if True:\n",
    ),
    "C2 lock batch drops a key": (
        "keys[start : start + LOCK_BATCH_KEYS]:\n                    stored",
        "keys[start : start + LOCK_BATCH_KEYS - 1]:\n                    stored",
    ),
    "C3 no LRU refresh on hit": (
        "                    if stored is not None:\n                        vectors.move_to_end(key)\n",
        "                    pass\n",
    ),
    "C4 key omits workspace": (
        "            self._tenant_id,\n            self._workspace_id,\n",
        '            self._tenant_id,\n            "",\n',
    ),
    "C5 evict at most one per batch": (
        "                while len(vectors) > self._max_entries:",
        "                if len(vectors) > self._max_entries:",
    ),
    "C6 fast path ignores duplicates": (
        "if generated is not None and len(inverse) == len(unique_rows) == generated.shape[0]:",
        "if generated is not None:",
    ),
    "C7 hits counted per distinct text": (
        "            hits = sum(1 for index in inverse if index not in generated_set)",
        "            hits = len(distinct) - len(missing)",
    ),
    "C8 entries share the batch buffer": (
        "            new_rows = _matrix_row_bytes(generated)",
        "            new_rows = list(generated)",
    ),
}
results = {}
try:
    for name, (a, b) in M.items():
        text = original.decode().replace("\r\n", "\n")
        assert text.count(a) == 1, name
        SRC.write_text(text.replace(a, b), encoding="utf-8", newline="\n")
        r = subprocess.run(
            [
                V,
                "-m",
                "scripts.run_pytest",
                "--target",
                W + "/tests/test_embedding_cache_batched.py",
                "--target",
                W + "/tests/test_embedding_cache.py",
                "--target",
                W + "/tests/test_document_index_array_embedder.py",
                "-q",
                "-x",
            ],
            capture_output=True,
            text=True,
        )
        last = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-200:]
        if r.returncode not in (0, 1) or (r.returncode == 1 and " failed" not in last):
            raise RuntimeError(f"{name} did not produce a valid test result: {last}")
        results[name] = ("KILLED" if r.returncode else "SURVIVED", last)
        print(name, results[name], flush=True)
finally:
    SRC.write_bytes(original)
assert hashlib.sha256(SRC.read_bytes()).hexdigest() == digest
print("restored", digest[:12])
log = Path(__file__).with_name("mutation_log_cache.json")
log.write_text(
    json.dumps({"source_sha256": digest, "results": results}, indent=1) + "\n", encoding="utf-8"
)
print("wrote", log.name)
