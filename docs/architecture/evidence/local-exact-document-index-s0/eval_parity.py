"""Committed evals/v1 retrieval cases on Chroma vs the throwaway exact prototype.

S0 evidence only.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO = Path(sys.argv[1])
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).parent))

from proto import ExactProto  # noqa: E402

from packages.evaluation.environment import EvaluationEnvironment  # noqa: E402
from packages.evaluation.fixtures import load_fixtures  # noqa: E402
from packages.evaluation.retrieval import run_retrieval_cases  # noqa: E402

fixtures = load_fixtures(REPO / "evals" / "v1")
out: dict = {}
ranked: dict = {}
for backend in ("chroma", "exact"):
    tmp = Path(tempfile.mkdtemp(prefix=f"evalparity-{backend}-"))
    stores = []

    def factory(name, embedder, tmp=tmp, stores=stores):
        s = ExactProto(tmp / f"{name}.sqlite3", embedder)
        stores.append(s)
        return s

    env = (
        EvaluationEnvironment(fixtures, tmp)
        if backend == "chroma"
        else EvaluationEnvironment(fixtures, tmp, store_factory=factory)
    )
    try:
        results, metrics = run_retrieval_cases(fixtures, env)
        out[backend] = {
            "metrics": metrics,
            "passed": sum(r.passed for r in results),
            "cases": len(results),
            "failed": [r.id for r in results if not r.passed],
        }
        ranked[backend] = {}
        for case in fixtures.retrieval_cases:
            k = int(case.get("k", fixtures.retrieval["top_k"]))
            for label, retr in (
                ("hybrid", env.retriever(case["corpus"])),
                ("dense", env.dense_retriever(case["corpus"])),
            ):
                res = retr.retrieve(case["question"], top_k=k)
                ranked[backend][f"{case['id']}/{label}"] = [
                    (
                        c.metadata.get("chunk_index"),
                        c.metadata.get("filename"),
                        None if c.distance is None else round(c.distance, 6),
                    )
                    for c in res.chunks
                ]
                raw = retr.store.query(case["question"], top_k=50)
                ranked[backend][f"{case['id']}/raw50"] = [
                    (
                        c.metadata.get("filename"),
                        c.metadata.get("chunk_index"),
                        round(c.distance, 6),
                    )
                    for c in raw
                ]
    finally:
        env.close()

diffs = {}
maxd = 0.0
for key, chroma_list in ranked["chroma"].items():
    exact_list = ranked["exact"][key]
    if [x[:2] for x in chroma_list] != [x[:2] for x in exact_list]:
        diffs[key] = {"chroma": chroma_list[:6], "exact": exact_list[:6]}
    for a, b in zip(chroma_list, exact_list, strict=False):
        if a[:2] == b[:2] and a[2] is not None and b[2] is not None:
            maxd = max(maxd, abs(a[2] - b[2]))
out["ranking_lists_compared"] = len(ranked["chroma"])
out["ranking_lists_differing"] = len(diffs)
out["max_abs_distance_diff_same_item"] = maxd
out["differences"] = diffs
print(json.dumps(out, indent=1, default=str))
