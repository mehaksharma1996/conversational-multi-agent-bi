"""Compare two R4 distance exports directly (contract section 7, R4).

``python -m scripts.document_index_r4_compare <export-a.json> <export-b.json> [--output FILE]``

Both exports come from ``tests/test_document_index_r4_export.py``. The comparison requires
identical fixture identities, then for every fixture, backend and query:

* each platform's store distance is within τ of its own float64 reference (R1, re-checked);
* the two platforms' store distances for the same chunk differ by at most 2τ (R4);
* a chunk returned on only one platform lies within 2τ of the k-th reference distance (a near tie),
  as R1 already allows on one platform.

If generated inputs differ between platforms (last-bit differences in NumPy's normal sampler), the
differing rows and queries are located from per-input hashes and excluded; the verdict is then
``pass_on_identical_inputs`` with the counts reported, never a plain ``pass``.

It prints a JSON summary and exits non-zero on any violation. It reads only the two exports.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "r4-distances/1":
        raise SystemExit(f"{path}: not an r4-distances/1 export")
    return data


def _by_query(rows: list[list[Any]]) -> dict[str, dict[str, tuple[float, float, float]]]:
    grouped: dict[str, dict[str, tuple[float, float, float]]] = {}
    for query, _rank, chunk_id, store_hex, ref_hex, kth_hex in rows:
        grouped.setdefault(query, {})[chunk_id] = (
            float.fromhex(store_hex),
            float.fromhex(ref_hex),
            float.fromhex(kth_hex),
        )
    return grouped


def _row(chunk_id: str) -> int:
    """Row index of a fixture chunk id (``c-id-<index>``, from ``tests.document_index_support``)."""
    return int(chunk_id.rsplit("-", 1)[1])


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    tau = float(a["tau"])
    violations: list[str] = []
    for side, export in (("a", a), ("b", b)):
        if export.get("worktree_clean") is False:
            violations.append(f"{side}: exported from a worktree with uncommitted changes")
    if float(b["tau"]) != tau:
        violations.append("tau differs")
    fixtures_a = {f["fixture"]: f for f in a["fixtures"]}
    fixtures_b = {f["fixture"]: f for f in b["fixtures"]}
    if set(fixtures_a) != set(fixtures_b):
        violations.append(f"fixture sets differ: {sorted(set(fixtures_a) ^ set(fixtures_b))}")
    compared = 0
    one_sided = 0
    input_differences: dict[str, dict[str, int]] = {}
    skipped = 0
    max_cross = 0.0
    max_reference = 0.0
    for name in sorted(set(fixtures_a) & set(fixtures_b)):
        fa, fb = fixtures_a[name], fixtures_b[name]
        rows_differ: set[int] = set()
        queries_differ: set[str] = set()
        if fa["identity_sha256"] != fb["identity_sha256"]:
            ha, hb = fa.get("input_hashes"), fb.get("input_hashes")
            if not ha or not hb or len(ha["rows"]) != len(hb["rows"]):
                violations.append(f"{name}: fixture identity differs")
                continue
            # Generated inputs can differ in the last bit between platforms. Compare only
            # identical inputs and report how many differ; never compare different inputs.
            rows_differ = {
                i for i, (x, y) in enumerate(zip(ha["rows"], hb["rows"], strict=True)) if x != y
            }
            queries_differ = {q for q in ha["queries"] if ha["queries"][q] != hb["queries"].get(q)}
            input_differences[name] = {"rows": len(rows_differ), "queries": len(queries_differ)}
        for backend in sorted(set(fa["backends"]) | set(fb["backends"])):
            if backend not in fa["backends"] or backend not in fb["backends"]:
                violations.append(f"{name}/{backend}: missing on one platform")
                continue
            qa, qb = _by_query(fa["backends"][backend]), _by_query(fb["backends"][backend])
            if set(qa) != set(qb):
                violations.append(f"{name}/{backend}: query sets differ")
            for query in sorted(set(qa) & set(qb)):
                if query in queries_differ:
                    skipped += len(qa[query]) + len(qb[query])
                    continue
                ra, rb = qa[query], qb[query]
                if rows_differ:
                    ra = {c: v for c, v in ra.items() if _row(c) not in rows_differ}
                    rb = {c: v for c, v in rb.items() if _row(c) not in rows_differ}
                    skipped += len(qa[query]) + len(qb[query]) - len(ra) - len(rb)
                for side, rows in (("a", ra), ("b", rb)):
                    for chunk_id, (store, ref, _) in rows.items():
                        if abs(store - ref) > tau:
                            violations.append(f"{name}/{backend}/{query}/{chunk_id}: R1 on {side}")
                for chunk_id in ra.keys() & rb.keys():
                    compared += 1
                    cross = abs(ra[chunk_id][0] - rb[chunk_id][0])
                    max_cross = max(max_cross, cross)
                    max_reference = max(max_reference, abs(ra[chunk_id][1] - rb[chunk_id][1]))
                    if cross > 2 * tau:
                        violations.append(f"{name}/{backend}/{query}/{chunk_id}: |a-b|={cross!r}")
                for chunk_id in ra.keys() ^ rb.keys():
                    one_sided += 1
                    _, ref, kth = ra.get(chunk_id) or rb[chunk_id]
                    if abs(ref - kth) > 2 * tau:
                        violations.append(f"{name}/{backend}/{query}/{chunk_id}: membership")
    return {
        "a": {"commit": a["commit"], "platform": a["environment"].get("platform")},
        "b": {"commit": b["commit"], "platform": b["environment"].get("platform")},
        "same_commit": a["commit"] == b["commit"],
        "tau": tau,
        "distances_compared": compared,
        "one_sided_near_tie_members": one_sided,
        "max_store_distance_difference": max_cross,
        "max_reference_distance_difference": max_reference,
        "inputs_differing": input_differences,
        "results_skipped_for_differing_inputs": skipped,
        "violations": violations[:50],
        "violation_count": len(violations),
        "r4": (
            "fail"
            if violations or not compared
            else "pass_on_identical_inputs"
            if input_differences
            else "pass"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("export_a", type=Path)
    parser.add_argument("export_b", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    summary = compare(_load(args.export_a), _load(args.export_b))
    text = json.dumps(summary, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if summary["r4"] != "fail" else 1


if __name__ == "__main__":
    sys.exit(main())
