# ruff: noqa: E501
# E501: mutation patterns are exact source snippets; wrapping them would change what they match.
"""Negative-control mutation runner for SEC-2 S3 (run from a throwaway copy of the tree).

Re-anchors the S1 controls to the S3 code, adds the S3 controls N1-N8 and the array-native
interface controls A1-A8. Each mutation edits one file in the copy, runs the named tests with the
repository's dotenv-isolated runner, records whether they failed, and restores the file. A
control that survives is reported, never hidden.

Usage (never from a working tree you care about)::

    git worktree add --detach <copy> <commit>
    python docs/architecture/evidence/local-exact-document-index-s3/mutate_s3.py <copy> <python> <out.json>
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
EMB = "src/documents/embedding.py"
CACHE = "src/documents/embedding_cache.py"
T = "tests/test_sqlite_document_index.py"
C = "tests/test_sqlite_document_index_cache.py"
S3 = "tests/test_document_index_s3.py"
SEL = "tests/test_document_index_selection.py"
REV = "tests/test_document_index_revocation.py"
ARR = "tests/test_document_index_array_embedder.py"

_S1 = Path(__file__).resolve().parents[1] / "local-exact-document-index-s1" / "mutate.py"


def _s1_mutations() -> list[dict]:
    """The S1 list, read without running the S1 script's module-level loop."""
    source = _S1.read_text(encoding="utf-8")
    head = source.split("\n\ndef run(", 1)[0]
    namespace: dict = {"__file__": str(_S1)}
    saved = sys.argv
    sys.argv = ["mutate.py", str(ROOT), PY, str(OUT)]
    try:
        exec(compile(head, str(_S1), "exec"), namespace)  # noqa: S102 - the repository's own file
    finally:
        sys.argv = saved
    return list(namespace["MUTATIONS"])


REANCHORED = {
    "M3": {
        "old": "                mask = entry.codes == code\n"
        "                candidates = entry.positions[mask]\n"
        "                distances = distances[mask]\n"
        "            return _select(candidates, distances, top_k)\n",
        "new": "                top, top_d = _select(entry.positions, distances, top_k)\n"
        "                keep = entry.codes[top] == code\n"
        "                return top[keep], top_d[keep]\n"
        "            return _select(candidates, distances, top_k)\n",
    },
    "M4": {
        "old": "    np.divide(matrix, safe[:, None], dtype=np.float64, out=normalized)\n",
        "new": "    normalized[:] = matrix\n",
    },
    "M5b": {
        "old": "        if expected_generation is not None and meta.generation != expected_generation:\n"
        "            raise IndexGenerationChanged()\n"
        "        if meta.chunk_count == 0:\n"
        "            return None\n",
        "new": "        if meta.chunk_count == 0:\n            return None\n",
    },
    "M11": {
        "old": "            return _select(candidates, distances, top_k)\n"
        "        except MemoryError as exc:\n"
        '            raise _failure("index_resource_exhausted", exc) from exc\n',
        "new": "            return _select(candidates, distances, top_k)\n"
        "        except MemoryError as exc:\n"
        '            raise _failure("index_key_mismatch", exc) from exc\n',
    },
    "M15": {
        "old": "    dots = np.vecdot(rows, query)\n",
        "new": "    dots = rows @ query\n",
    },
    # Writes and reloads digest through ``_digest_block`` since 1ea1a26; the S1 anchor in
    # ``_digest_row`` no longer reaches production and survived on 2026-12-16. Drop the same fields.
    "M17": {
        "old": "                    map(named.__getitem__, filenames),\n"
        "                    _length_prefixes(list(map(len, bodies))),\n"
        "                    bodies,\n"
        "                    _length_prefixes(list(map(len, metas))),\n"
        "                    metas,\n",
        "new": "                    _length_prefixes(list(map(len, bodies))),\n"
        "                    bodies,\n",
    },
}
EXTRA_TESTS = {
    "M15": [f"{S3}::test_r1_and_streamed_equality_at_1024_dimensions"],
    "M17": [f"{SEL}::test_the_stored_digest_matches_an_independent_framing"],
}

S3_MUTATIONS = [
    {
        "id": "N1",
        "control": "stale ranking: generation recheck before fetching rows removed",
        "file": IDX,
        "old": "                if self._snapshot(meta, query_vector, expected_generation) != key:\n"
        "                    return None\n"
        "                return self._with_rows(positions, distances)\n",
        "new": "                return self._with_rows(positions, distances)\n",
        "tests": [f"{S3}::test_a_replacement_while_scoring_is_redone_on_one_generation"],
    },
    {
        "id": "N2",
        "control": "unstable selection (default argsort) instead of the stable sort",
        "file": IDX,
        "old": '    order = np.argsort(distances, kind="stable")[:top_k]\n',
        "new": "    order = np.argsort(distances)[:top_k]\n",
        "tests": [
            f"{S3}::test_selection_equals_the_full_stable_sort",
            f"{T}::test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position",
        ],
    },
    {
        "id": "N2b",
        "control": "partition prefix without boundary ties (the rejected S3 optimisation)",
        "file": IDX,
        "old": '    order = np.argsort(distances, kind="stable")[:top_k]\n',
        "new": "    if top_k < distances.size:\n"
        "        part = np.argpartition(distances, top_k - 1)[:top_k]\n"
        '        order = part[np.argsort(distances[part], kind="stable")]\n'
        "    else:\n"
        '        order = np.argsort(distances, kind="stable")[:top_k]\n',
        "tests": [f"{S3}::test_selection_equals_the_full_stable_sort"],
    },
    {
        "id": "N4",
        "control": "metadata filename equality skipped in column validation",
        "file": IDX,
        "old": '            return list(map(dict.get, objects, repeat("filename"))) == list(filenames)\n',
        "new": "            return True\n",
        "tests": [f"{S3}::test_column_validation_decides_exactly_like_the_per_row_reference"],
    },
    {
        "id": "N5",
        "control": "metadata length prefix omitted from the block digest",
        "file": IDX,
        "old": "                    _length_prefixes(list(map(len, metas))),\n                    metas,\n",
        "new": "                    metas,\n",
        "tests": [
            f"{S3}::test_column_validation_decides_exactly_like_the_per_row_reference",
            f"{SEL}::test_the_stored_digest_matches_an_independent_framing",
        ],
    },
    {
        "id": "W1",
        "control": "writer emits insertion order instead of canonical key order",
        "file": IDX,
        "old": '                sort_keys=True,\n                separators=(",\\n", ":"),\n',
        "new": '                sort_keys=False,\n                separators=(",\\n", ":"),\n',
        "tests": [f"{S3}::test_writer_metadata_bytes"],
    },
    {
        "id": "W2",
        "control": "writer reuses first metadata for all rows in a block",
        "file": IDX,
        "old": "                digest, positions, ids, names, texts, metadata, vectors, meta.dimensions * 4\n",
        "new": "                digest, positions, ids, names, texts, metadata[:1] * len(ids), vectors, meta.dimensions * 4\n",
        "tests": [f"{S3}::test_writer_blocks_match_scalar_digest_and_reject_tampering"],
    },
    {
        "id": "N6",
        "control": "scoring always under the file lock (unlocked scoring disabled)",
        "file": IDX,
        "old": "        ranked = self._query_unlocked_scoring(\n",
        "new": "        ranked = None and self._query_unlocked_scoring(\n",
        "tests": [f"{S3}::test_queries_on_one_index_score_concurrently"],
    },
    {
        "id": "N7",
        "control": "closure checked before retirement",
        "file": IDX,
        "old": "        if self._retired or self._cache.is_retired(self._path_key, self._index_id):\n"
        "            self._retired = True\n"
        '            raise _failure("index_retired")\n'
        "        if self._closed:\n"
        '            raise RuntimeError("This document index store is closed.")\n',
        "new": "        if self._closed:\n"
        '            raise RuntimeError("This document index store is closed.")\n'
        "        if self._retired or self._cache.is_retired(self._path_key, self._index_id):\n"
        "            self._retired = True\n"
        '            raise _failure("index_retired")\n',
        "tests": [f"{REV}::test_deletion_during_retrieval_refuses_before_the_model_call"],
    },
    {
        "id": "N8",
        "control": "integer position type check dropped",
        "file": IDX,
        "old": "        not set(map(type, positions)) <= {int}\n        or positions",
        "new": "        positions",
        "tests": [f"{S3}::test_a_non_integer_position_is_refused_as_unreadable"],
    },
    {
        "id": "A1",
        "control": "array result not copied (caller-side mutation reaches the index)",
        "file": EMB,
        "old": '    owned: npt.NDArray[Any] = np.array(result, dtype=result.dtype.newbyteorder("="), order="C")\n',
        "new": "    owned: npt.NDArray[Any] = result\n",
        "tests": [
            f"{ARR}::test_mutating_returned_arrays_after_return_changes_nothing",
            f"{ARR}::test_embedding_matrix_returns_an_owned_contiguous_native_copy",
        ],
    },
    {
        "id": "A2",
        "control": "array dtype check removed",
        "file": EMB,
        "old": '    if result.dtype.kind != "f" or result.dtype.itemsize not in _EXACT_FLOAT_SIZES:\n',
        "new": "    if False:\n",
        "tests": [f"{ARR}::test_invalid_arrays_are_refused_and_the_previous_index_stays_served"],
    },
    {
        "id": "A3",
        "control": "truthy opt-in instead of the literal True",
        "file": EMB,
        "old": '    return getattr(embedder, "array_native", False) is True and callable(\n',
        "new": '    return bool(getattr(embedder, "array_native", False)) and callable(\n',
        "tests": [f"{ARR}::test_only_a_literal_true_opts_in"],
    },
    {
        "id": "A4",
        "control": "non-ndarray results (lists, masked arrays) accepted",
        "file": EMB,
        "old": "    if type(result) is not np.ndarray:\n",
        "new": "    if not isinstance(result, (np.ndarray, list)):\n",
        "tests": [f"{ARR}::test_invalid_arrays_are_refused_and_the_previous_index_stays_served"],
    },
    {
        "id": "A5",
        "control": "array path skips fused normalisation (no finite check, no normalisation)",
        "file": IDX,
        "old": "        if not finite or not np.isfinite(values).all():\n"
        "            finite = False\n"
        "            continue\n"
        "        if normalized is None:\n"
        '            normalized = np.empty((len(chunks), width), dtype="<f4")\n'
        '        norms = np.sqrt(np.einsum("ij,ij->i", values, values))\n'
        "        safe = np.where(norms > 0.0, norms, 1.0)\n"
        "        np.divide(\n"
        "            values, safe[:, None], dtype=np.float64, out=normalized[start : start + len(batch)]\n"
        "        )\n",
        "new": "        if normalized is None:\n"
        '            normalized = np.empty((len(chunks), width), dtype="<f4")\n'
        "        normalized[start : start + len(batch)] = values\n",
        "tests": [
            f"{ARR}::test_list_and_array_paths_store_digest_and_rank_identically",
            f"{ARR}::test_invalid_arrays_are_refused_and_the_previous_index_stays_served",
        ],
    },
    {
        "id": "A6",
        "control": "array path drops the cross-batch width check",
        "file": IDX,
        "old": "    _check_width(widths)\n",
        "new": "",
        "tests": [
            f"{ARR}::test_widths_must_agree_across_batches",
            f"{ARR}::test_invalid_arrays_are_refused_and_the_previous_index_stays_served",
        ],
    },
    {
        "id": "W3",
        "control": "writer silently narrows later batches to the initial dtype",
        "file": IDX,
        # Re-anchored with the fused P9 normalisation: each batch is widened to float64 and normalised in place of
        # the old dtype-promoting copy, so the fault is a later batch narrowed before widening.
        "old": "        values = np.ascontiguousarray(block, dtype=np.float64)\n",
        "new": "        values = np.ascontiguousarray(block.astype(np.float16) if start else block, dtype=np.float64)\n",
        "tests": [
            f"{ARR}::test_direct_batch_copy_matches_owned_concatenation",
            f"{ARR}::test_fused_normalisation_is_bitwise_identical_to_normalize_rows",
        ],
    },
    {
        "id": "W4",
        "control": "writer reverses the columns of each copied batch",
        "file": IDX,
        "old": "        values = np.ascontiguousarray(block, dtype=np.float64)\n",
        "new": "        values = np.ascontiguousarray(block[:, ::-1], dtype=np.float64)\n",
        "tests": [
            f"{ARR}::test_direct_batch_copy_matches_owned_concatenation",
            f"{ARR}::test_fused_normalisation_is_bitwise_identical_to_normalize_rows",
        ],
    },
    {
        "id": "W5",
        "control": "normalization narrows operands before division",
        "file": IDX,
        "old": "    np.divide(matrix, safe[:, None], dtype=np.float64, out=normalized)\n",
        "new": "    np.divide(matrix, safe[:, None], dtype=np.float32, out=normalized)\n",
        "tests": [
            f"{S3}::test_normalization_matches_previous_bytes",
            f"{S3}::test_normalization_preserves_float64_range_until_the_final_cast",
        ],
    },
    {
        "id": "W5b",
        "control": "fused array-path normalization narrows operands before division",
        "file": IDX,
        "old": "            values, safe[:, None], dtype=np.float64, out=normalized[start : start + len(batch)]\n",
        "new": "            values, safe[:, None], dtype=np.float32, out=normalized[start : start + len(batch)]\n",
        "tests": [
            f"{ARR}::test_fused_normalisation_is_bitwise_identical_to_normalize_rows",
            f"{ARR}::test_direct_batch_copy_matches_owned_concatenation",
        ],
    },
    {
        "id": "A7",
        "control": "embedding cache stores writable buffers instead of immutable bytes",
        "file": CACHE,
        "old": "                    vectors[key] = stored\n",
        "new": "                    vectors[key] = bytearray(stored)\n",
        "tests": [f"{ARR}::test_cached_arrays_equal_lists_and_cannot_be_changed_by_callers"],
    },
    {
        "id": "A8",
        "control": "caching decorator always claims array-native (list inner converted per batch)",
        "file": CACHE,
        "old": "        return is_array_native(self._inner)\n",
        "new": "        return True\n",
        "tests": [
            f"{ARR}::test_the_caching_decorator_is_array_native_only_when_its_inner_embedder_is"
        ],
    },
]


def mutations() -> list[dict]:
    result = []
    for mutation in _s1_mutations():
        mutation = dict(mutation)
        mutation.update(REANCHORED.get(mutation["id"], {}))
        mutation["tests"] = list(mutation["tests"]) + EXTRA_TESTS.get(mutation["id"], [])
        result.append(mutation)
    return result + S3_MUTATIONS


def run(tests: list[str]) -> tuple[bool, str]:
    args = [PY, "-m", "scripts.run_pytest"]
    for path in dict.fromkeys(test.partition("::")[0] for test in tests):
        args += ["--target", str(ROOT / path)]
    names = " or ".join(test.split("::")[1] for test in tests)
    args += ["-q", "-p", "no:randomly", "-p", "no:cacheprovider", "-k", names]
    completed = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, errors="replace")
    tail = [line for line in completed.stdout.splitlines() if "passed" in line or "failed" in line]
    return completed.returncode != 0, (tail[-1] if tail else completed.stdout[-300:]).strip()


def main() -> None:
    selected = mutations()
    results = []
    baseline_failed, baseline = run([test for m in selected for test in m["tests"]])
    results.append({"id": "baseline", "tests_failed": baseline_failed, "summary": baseline})
    print("baseline", "FAILED" if baseline_failed else "passes", baseline, flush=True)
    for mutation in selected:
        target = ROOT / mutation["file"]
        original = target.read_bytes()
        text = original.decode("utf-8").replace("\r\n", "\n")
        if text.count(mutation["old"]) != 1:
            results.append({"id": mutation["id"], "error": "pattern not unique or missing"})
            print(mutation["id"], "PATTERN MISSING", flush=True)
            continue
        target.write_text(text.replace(mutation["old"], mutation["new"]), encoding="utf-8")
        try:
            killed, summary = run(mutation["tests"])
        finally:
            target.write_bytes(original)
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


if __name__ == "__main__":
    main()
