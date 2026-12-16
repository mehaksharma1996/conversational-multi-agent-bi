"""Compare two R4 distance exports directly (contract section 7, R4).

``python -m scripts.document_index_r4_compare <export-a.json> <export-b.json> [--output FILE]``

Both exports come from ``tests/test_document_index_r4_export.py``. The comparison requires
identical fixture identities, then for every fixture, backend and query:

* each platform's store distance is within τ of its own float64 reference (R1, re-checked);
* the two platforms' store distances for the same chunk differ by at most 2τ (R4);
* a chunk returned on only one platform lies within 2τ of the k-th reference distance (a near tie),
  as R1 already allows on one platform.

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
    max_cross = 0.0
    max_reference = 0.0
    for name in sorted(set(fixtures_a) & set(fixtures_b)):
        fa, fb = fixtures_a[name], fixtures_b[name]
        if fa["identity_sha256"] != fb["identity_sha256"]:
            violations.append(f"{name}: fixture identity differs")
            continue
        for backend in sorted(set(fa["backends"]) | set(fb["backends"])):
            if backend not in fa["backends"] or backend not in fb["backends"]:
                violations.append(f"{name}/{backend}: missing on one platform")
                continue
            qa, qb = _by_query(fa["backends"][backend]), _by_query(fb["backends"][backend])
            if set(qa) != set(qb):
                violations.append(f"{name}/{backend}: query sets differ")
            for query in sorted(set(qa) & set(qb)):
                ra, rb = qa[query], qb[query]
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
        "violations": violations[:50],
        "violation_count": len(violations),
        "r4": "pass" if not violations and compared else "fail",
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
    return 0 if summary["r4"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
