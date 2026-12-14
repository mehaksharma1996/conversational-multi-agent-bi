"""Matched A/B driver: run selected document_index measurements from one repo tree."""
import json, sys, tempfile
from pathlib import Path
root = Path(sys.argv[1]); sys.path.insert(0, str(root))
what, dim, backend = sys.argv[2], int(sys.argv[3]), sys.argv[4]
import scripts.document_index_benchmark as b
import os
import importlib.util, numpy as _np
import src.documents.sqlite_index as _m
_v = os.environ.get("AB_REVERT", "")
if _v:
    _spec = importlib.util.spec_from_file_location("base_sqlite_index", r"C:/Users/mehak/AppData/Local/Temp/claude/s/685352986924/scratchpad/s3/basefull/src/documents/sqlite_index.py")
    _base = importlib.util.module_from_spec(_spec); sys.modules["base_sqlite_index"] = _base; _spec.loader.exec_module(_base)
    if "validate" in _v: _m._validate_block = _base._validate_block
    if "kernel" in _v: _m.score_rows = _base.score_rows
    if "select" in _v: _m._select = _base._select
if os.environ.get("AB_LOCKED") == "1":
    import src.documents.sqlite_index as _m
    _m.SqliteDocumentStore._query_unlocked_scoring = lambda self, *a, **k: None
with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    if what == "main":
        prof = b._Profile(dims=(dim,), chunk_counts=(5000,), reps=300, cold_runs=1, memory_runs=1,
                          many_counts=(1,), concurrency_seconds=8.0, replacements=2)
        r = b.in_process(backend, dim, 5000, work, prof)
        out = {k: (v["p95"] if isinstance(v, dict) and "p95" in v else v) for k, v in r.items()}
        out["P8_qps"] = r["P8_8x40_ms"]["throughput_qps"]
    else:
        r = b.child_concurrency(backend, dim, 5000, 8.0, work)
        out = {"P13_p95": r["P13_other_indexes_ms"]["p95"], "n": r["P13_other_indexes_ms"]["n"],
               "replaced_p95": r["replaced_index_ms_including_lock_wait"]["p95"], "errors": r["errors"], "mixed": r["mixed_results"]}
print(json.dumps(out))
