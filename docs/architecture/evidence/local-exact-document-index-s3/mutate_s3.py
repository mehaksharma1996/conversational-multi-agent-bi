"""SEC-2 S3 negative controls: each mutation of the S3 changes must make its named test fail.

Usage: python mutate_s3.py <repo_root> <scratch_dir>
Copies the tree (src, tests, packages, config, apps, scripts, pytest.ini, pyproject.toml) into the
scratch dir per mutation, applies one textual change, and runs the named pytest targets there.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO, SCRATCH = Path(sys.argv[1]), Path(sys.argv[2])
STORE = "src/documents/sqlite_index.py"
S3 = "tests/test_document_index_s3.py"
REVOKE = "tests/test_document_index_revocation.py"

MUTATIONS = [
    ("N1 fetch skips the generation re-check", STORE,
     "if self._snapshot(meta, query_vector, expected_generation) != key:",
     "if False:", [f"{S3}::test_a_replacement_while_scoring_is_redone_on_one_generation"]),
    ("N2 partition drops ties at the k-th place", STORE,
     "candidates = np.flatnonzero(distances <= kth)",
     "candidates = np.argpartition(distances, top_k - 1)[:top_k]",
     [f"{S3}::test_partition_selection_equals_the_full_stable_sort"]),
    ("N3 BLAS matrix-vector kernel", STORE,
     "dots = np.vecdot(rows, query)", "dots = rows @ query",
     [f"{S3}::test_r1_and_streamed_equality_at_1024_dimensions"]),
    ("N4 metadata filename check skipped", STORE,
     'return list(map(dict.get, objects, repeat("filename"))) == list(filenames)', "return True",
     [f"{S3}::test_column_validation_decides_exactly_like_the_per_row_reference"]),
    ("N5 block digest drops the metadata length prefix", STORE,
     "                    _length_prefixes(list(map(len, metas))),\n", "",
     [f"{S3}::test_column_validation_decides_exactly_like_the_per_row_reference"]),
    ("N6 scoring holds the file lock (always the locked path)", STORE,
     "        ranked = self._query_unlocked_scoring(", "        ranked = None and self._query_unlocked_scoring(",
     [f"{S3}::test_queries_on_one_index_score_concurrently"]),
    ("N7 closure checked before retirement", STORE,
     "        if self._retired or self._cache.is_retired(self._path_key, self._index_id):\n"
     "            self._retired = True\n"
     "            raise _failure(\"index_retired\")\n"
     "        if self._closed:\n"
     "            raise RuntimeError(\"This document index store is closed.\")\n",
     "        if self._closed:\n"
     "            raise RuntimeError(\"This document index store is closed.\")\n"
     "        if self._retired or self._cache.is_retired(self._path_key, self._index_id):\n"
     "            self._retired = True\n"
     "            raise _failure(\"index_retired\")\n",
     [f"{REVOKE}::test_deletion_during_retrieval_refuses_before_the_model_call"]),
    ("N8 position type check removed", STORE,
     "        not set(map(type, positions)) <= {int}\n        or ", "        ",
     [f"{S3}::test_a_non_integer_position_is_refused_as_unreadable"]),
]

COPY = ["src", "tests", "packages", "config", "apps", "scripts", "evals", "pytest.ini", "pyproject.toml"]


def tree(name: str) -> Path:
    target = SCRATCH / name
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    for item in COPY:
        source = REPO / item
        if source.is_dir():
            shutil.copytree(source, target / item, ignore=shutil.ignore_patterns("__pycache__"))
        elif source.exists():
            shutil.copy2(source, target / item)
    return target


def run(root: Path, targets: list[str]) -> tuple[bool, str]:
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.run_pytest", *[f"--target={t.split('::')[0]}" for t in targets],
         "-q", "-x", "-p", "no:cacheprovider", "-k", " or ".join(t.split("::")[1] for t in targets)],
        cwd=root, capture_output=True, text=True, timeout=900,
    )
    tail = (completed.stdout.strip().splitlines() or [""])[-1]
    return completed.returncode == 0, tail


results = []
baseline = tree("baseline")
ok, tail = run(baseline, sorted({t for *_, ts in MUTATIONS for t in ts}))
results.append({"mutation": "baseline (unmutated)", "tests_pass": ok, "tail": tail})
print(json.dumps(results[-1]), flush=True)
for index, (name, path, old, new, targets) in enumerate(MUTATIONS, start=1):
    root = tree(f"m{index}")
    file = root / path
    text = file.read_text(encoding="utf-8")
    if text.count(old) != 1:
        results.append({"mutation": name, "error": f"anchor found {text.count(old)} times"})
        print(json.dumps(results[-1]), flush=True)
        continue
    file.write_text(text.replace(old, new), encoding="utf-8")
    ok, tail = run(root, targets)
    results.append({"mutation": name, "killed": not ok, "tests": targets, "tail": tail})
    print(json.dumps(results[-1]), flush=True)
    shutil.rmtree(root, ignore_errors=True)
(SCRATCH / "mutation_log_s3.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
