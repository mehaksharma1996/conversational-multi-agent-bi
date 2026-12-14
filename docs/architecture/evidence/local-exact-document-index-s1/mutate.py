# ruff: noqa: E501
# E501: mutation patterns are exact source snippets; wrapping them would change what they match.
"""Negative-control mutation runner for SEC-2 S1 (run from a throwaway copy of the tree).

Each mutation edits one source or test helper in the copy, runs the named tests with the
repository's dotenv-isolated runner, records whether they failed, and restores the file.
Usage: python mutate.py <copy_root> <python> <out.json>
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
PY = sys.argv[2]
OUT = Path(sys.argv[3])
IDX = "src/documents/sqlite_index.py"
T = "tests/test_sqlite_document_index.py"
C = "tests/test_sqlite_document_index_cache.py"
E = "tests/test_sqlite_document_index_encryption.py"
CT = "tests/test_document_index_contract.py"
SUP = "tests/document_index_support.py"

MUTATIONS = [
    {
        "id": "M1",
        "control": "perturbed ranking: first two results swapped outside a near-tie group",
        "file": IDX,
        "old": '    order = np.argsort(distances, kind="stable")[:top_k]\n',
        "new": '    order = np.argsort(distances, kind="stable")[:top_k]\n'
        "    if order.size >= 2:\n        order[[0, 1]] = order[[1, 0]]\n",
        "tests": [f"{T}::test_r1_every_query_matches_the_float64_reference"],
    },
    {
        "id": "M2",
        "control": "wrong tie-break: descending position",
        "file": IDX,
        "old": '    order = np.argsort(distances, kind="stable")[:top_k]\n',
        "new": "    order = np.lexsort((-positions, distances))[:top_k]\n",
        "tests": [f"{T}::test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position"],
    },
    {
        "id": "M3",
        "control": "filename filter applied after top-k instead of before ranking",
        "file": IDX,
        "old": "                    mask = entry.codes == code\n"
        "                    candidates = entry.positions[mask]\n"
        "                    distances = distances[mask]\n"
        "                return _select(candidates, distances, top_k)\n",
        "new": "                    top, top_d = _select(entry.positions, distances, top_k)\n"
        "                    keep = entry.codes[top] == code\n"
        "                    return top[keep], top_d[keep]\n"
        "                return _select(candidates, distances, top_k)\n",
        "tests": [f"{T}::test_filename_filter_is_applied_before_ranking"],
    },
    {
        "id": "M4",
        "control": "un-normalised stored vectors",
        "file": IDX,
        "old": '    return np.ascontiguousarray((matrix / safe[:, None]).astype("<f4"))\n',
        "new": '    return np.ascontiguousarray(matrix.astype("<f4"))\n',
        "tests": [f"{T}::test_r1_every_query_matches_the_float64_reference"],
    },
    {
        "id": "M5",
        "control": "generation dropped from the cache key (stale matrix after another process replaces)",
        "file": IDX,
        "old": "            meta.generation,\n            meta.embedding_model,\n",
        "new": "            0,\n            meta.embedding_model,\n",
        "tests": [f"{C}::test_second_process_sees_replacement_and_retirement"],
    },
    {
        "id": "M5b",
        "control": "expected_generation check dropped from query",
        "file": IDX,
        "old": "                if expected_generation is not None and meta.generation != expected_generation:\n"
        "                    raise IndexGenerationChanged()\n"
        "                if meta.chunk_count == 0:\n"
        "                    return []\n"
        "                if query_vector",
        "new": "                if meta.chunk_count == 0:\n"
        "                    return []\n"
        "                if query_vector",
        "tests": [
            f"{T}::test_every_replacement_advances_the_generation_even_with_identical_content"
        ],
    },
    {
        "id": "M6",
        "control": "cross-scope open: scope check removed",
        "file": IDX,
        "old": '        if meta.scope != self.scope:\n            raise _failure("index_scope_mismatch")\n',
        "new": "",
        "tests": [f"{T}::test_scope_swapped_file_fails_closed"],
    },
    {
        "id": "M7",
        "control": "recorded chunk count n+1: row-count check removed (digest still present)",
        "file": IDX,
        "old": '        if expected != meta.chunk_count:\n            raise _failure("index_unreadable")\n',
        "new": "",
        "tests": [f"{T}::test_tampered_or_malformed_files_fail_closed_at_open"],
    },
    {
        "id": "M7b",
        "control": "recorded chunk count n+1: row-count check and digest comparison both removed",
        "file": IDX,
        "old": '        if expected != meta.chunk_count:\n            raise _failure("index_unreadable")\n'
        "        if not secrets.compare_digest(digest.hexdigest(), meta.content_digest):\n"
        '            raise _failure("index_unreadable")\n',
        "new": "",
        "tests": [f"{T}::test_tampered_or_malformed_files_fail_closed_at_open"],
    },
    {
        "id": "M7c",
        "control": "digest comparison removed (row-count check still present): tampered content",
        "file": IDX,
        "old": "        if not secrets.compare_digest(digest.hexdigest(), meta.content_digest):\n"
        '            raise _failure("index_unreadable")\n',
        "new": "",
        "tests": [f"{T}::test_tampered_or_malformed_files_fail_closed_at_open"],
    },
    {
        "id": "M8",
        "control": "cache key without index_id",
        "file": IDX,
        "old": "            self._path_key,\n            meta.index_id,\n",
        "new": '            self._path_key,\n            "",\n',
        "tests": [f"{C}::test_recreated_file_never_uses_an_entry_of_the_old_file"],
    },
    {
        "id": "M9",
        "control": "commit outcome unknown: path entries not dropped",
        "file": IDX,
        "old": '            self._cache.invalidate_path(self._path_key, "commit_unknown")\n',
        "new": "",
        "tests": [
            f"{T}::test_failed_replacement_keeps_the_previous_generation_and_caches_nothing_new",
            f"{T}::test_commit_that_succeeds_but_reports_failure_serves_the_committed_generation",
        ],
    },
    {
        "id": "M10",
        "control": "retirement only closes, without committing state = retired",
        "file": IDX,
        "old": '            self._write(mutate, "retire")\n            self._mark_retired(self._index_id, counted=False)\n',
        "new": "            self._mark_retired(self._index_id, counted=False)\n",
        "tests": [f"{C}::test_second_process_sees_replacement_and_retirement"],
    },
    {
        "id": "M11",
        "control": "NumPy MemoryError mapped to index_key_mismatch",
        "file": IDX,
        "old": '            except MemoryError as exc:\n                raise _failure("index_resource_exhausted", exc) from exc\n        finally:\n            self._cache.release(entry)\n',
        "new": '            except MemoryError as exc:\n                raise _failure("index_key_mismatch", exc) from exc\n        finally:\n            self._cache.release(entry)\n',
        "tests": [
            f"{C}::test_numpy_memory_error_is_a_resource_failure_and_caches_nothing",
            f"{E}::test_memory_errors_from_numpy_or_a_healthy_file_are_resource_failures",
        ],
    },
    {
        "id": "M12",
        "control": "R1 rank rule uses tau instead of 2 tau",
        "file": SUP,
        "old": "    rank_window: float = 2 * TAU,\n",
        "new": "    rank_window: float = TAU,\n",
        "tests": [f"{T}::test_r1_rank_rule_needs_2tau_not_tau"],
    },
    {
        "id": "M13",
        "control": "eviction counted as releasing memory still held by a reader",
        "file": IDX,
        "old": "        self._resident_bytes -= entry.nbytes\n        if entry.references > 0:\n            self._detached_bytes += entry.nbytes\n",
        "new": "        self._resident_bytes -= entry.nbytes\n",
        "tests": [f"{C}::test_evicted_entry_still_referenced_keeps_counting_until_released"],
    },
    {
        "id": "M14",
        "control": "unconditional cache insertion after invalidation or retirement",
        "file": IDX,
        "old": "            admissible = (\n",
        "new": "            admissible = True or (\n",
        "tests": [f"{C}::test_publication_after_invalidation_or_retirement_is_never_resident"],
    },
    {
        "id": "M15",
        "control": "BLAS matmul kernel instead of the per-row einsum kernel",
        "file": IDX,
        "old": '    dots = np.einsum("ij,j->i", rows, query)\n',
        "new": "    dots = rows @ query\n",
        "tests": [f"{T}::test_r2_tie_order_survives_the_streaming_path"],
    },
    {
        "id": "M16",
        "control": "embedding-model identity check removed",
        "file": IDX,
        "old": "        if meta.embedding_model != self.embedding_model or meta.dimensions > MAX_DIMENSIONS:\n",
        "new": "        if meta.dimensions > MAX_DIMENSIONS:\n",
        "tests": [f"{T}::test_model_identity_mismatch_fails_closed"],
    },
    {
        "id": "M17",
        "control": "digest omits filename and metadata",
        "file": IDX,
        # The row framing is one ``update`` since SEC-2 S2; the mutation drops the same two fields.
        "old": '        b"\\x00" if filename is None else b"\\x01" + filename.encode("utf-8"),\n'
        '        content.encode("utf-8"),\n        metadata.encode("utf-8"),\n',
        "new": '        content.encode("utf-8"),\n',
        "tests": [f"{T}::test_tampered_or_malformed_files_fail_closed_at_open"],
    },
    {
        "id": "M18",
        "control": "keyed open of a plaintext file allowed (header check removed, plaintext fallback)",
        "file": IDX,
        "old": '                if self._key is not None and header == _SQLITE_MAGIC:\n                    raise _failure("index_key_mismatch")\n',
        "new": "                if self._key is not None and header == _SQLITE_MAGIC:\n                    self._key = None\n",
        "tests": [f"{E}::test_key_mismatches_fail_closed_and_leave_the_file_untouched"],
    },
    {
        "id": "M19",
        "control": "writer refreshes the cache before COMMIT (no reader-only publication)",
        "file": IDX,
        "old": "        try:\n            with self._guard():\n                self._commit()\n",
        "new": "        self._load(self._read_meta(connection), (self._path_key, self._read_meta(connection).index_id, self.scope, self._read_meta(connection).generation, self.embedding_model, self._read_meta(connection).dimensions, 1)) if self._read_meta(connection).chunk_count else None\n"
        "        try:\n            with self._guard():\n                self._commit()\n",
        "tests": [
            f"{T}::test_a_writer_never_publishes_an_uncommitted_generation",
            f"{T}::test_failed_replacement_keeps_the_previous_generation_and_caches_nothing_new",
        ],
    },
]


def run(tests: list[str]) -> tuple[bool, str]:
    args = [PY, "-m", "scripts.run_pytest"]
    for test in tests:
        path, _, node = test.partition("::")
        args += ["--target", str(ROOT / path)]
    names = " or ".join(test.split("::")[1] for test in tests)
    args += ["-q", "-p", "no:randomly", "-k", names]
    completed = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, errors="replace")
    tail = [line for line in completed.stdout.splitlines() if "passed" in line or "failed" in line]
    return completed.returncode != 0, (tail[-1] if tail else completed.stdout[-300:]).strip()


results = []
baseline_failed, baseline = run([test for m in MUTATIONS for test in m["tests"]])
results.append({"id": "baseline", "killed": baseline_failed, "summary": baseline})
for mutation in MUTATIONS:
    target = ROOT / mutation["file"]
    original = target.read_text(encoding="utf-8")
    if original.count(mutation["old"]) != 1:
        results.append({"id": mutation["id"], "error": "pattern not unique or missing"})
        continue
    target.write_text(original.replace(mutation["old"], mutation["new"]), encoding="utf-8")
    try:
        killed, summary = run(mutation["tests"])
    finally:
        target.write_text(original, encoding="utf-8")
    results.append(
        {
            "id": mutation["id"],
            "control": mutation["control"],
            "file": mutation["file"],
            "tests": mutation["tests"],
            "killed": killed,
            "summary": summary,
        }
    )
    print(mutation["id"], "KILLED" if killed else "SURVIVED", summary, flush=True)
OUT.write_text(json.dumps(results, indent=2), encoding="utf-8")
