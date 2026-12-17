"""R4 supplementary replay: the 1,024-d fixture on identical inputs on every platform.

NumPy's normal sampler draws rare tail values through the platform ``log``/``exp``. As a result,
rows 373 and 842 of the frozen ``r1-1024-streamed`` fixture differ in their last bits between
Windows and Linux. The main R4 export (``test_document_index_r4_export.py``) stays unchanged and
excludes those results from its comparison.

This replay closes that gap without altering the frozen fixture. The exact Windows values of the
two rows (little-endian float64, committed in ``fixtures/document_index_r4_replay_1024.json``)
overwrite the generated rows. The test then asserts that the patched inputs equal the Windows
fixture identity, so every platform indexes byte-identical inputs. When
``DOCUMENT_INDEX_R4_EXPORT`` names a directory, the replay writes
``r4-replay-<system>-py<x.y>.json`` in the same schema, for
``scripts/document_index_r4_compare.py``. The inputs are synthetic only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

import numpy as np

from scripts.document_index_benchmark import environment
from tests.document_index_support import TAU
from tests.test_document_index_r4_export import (
    BACKENDS,
    EXPORT_VARIABLE,
    _commit,
    _fixtures,
    _identity,
    _input_hashes,
    _rows,
    _worktree_clean,
)

ROWS_FILE = Path(__file__).resolve().parent / "fixtures" / "document_index_r4_replay_1024.json"


def _replay_inputs() -> tuple[dict[str, Any], np.ndarray, dict[str, np.ndarray], int]:
    spec = json.loads(ROWS_FILE.read_text(encoding="utf-8"))
    raw = base64.b64decode(spec["values_base64"])
    assert hashlib.sha256(raw).hexdigest() == spec["values_sha256"]
    values = np.frombuffer(raw, dtype=spec["dtype"]).reshape(spec["shape"])
    fixture = next(f for f in _fixtures() if f[0] == spec["fixture"])
    _, _, generated, queries, top_k = fixture
    stored = np.array(generated, dtype=np.float64, copy=True)
    stored[spec["rows"]] = values
    return spec, stored, queries, top_k


def test_replayed_rows_reproduce_the_source_fixture_exactly() -> None:
    spec, stored, queries, _ = _replay_inputs()
    assert spec["rows"] == [373, 842] and spec["shape"] == [2, 1024]
    hashes = _input_hashes(stored, queries)["rows"]
    assert {str(i): hashes[i] for i in spec["rows"]} == spec["row_hashes"]
    assert _identity(stored, queries) == spec["source_fixture_identity_sha256"]
    # The replay rows are genuinely the platform-dependent ones: the other platform's
    # generated values differ, which is why the main export excludes them.
    assert spec["other_platform_row_hashes"] != spec["row_hashes"]


def test_r4_replay_export_on_identical_inputs(tmp_path: Path) -> None:
    spec, stored, queries, top_k = _replay_inputs()
    name = f"{spec['fixture']}-replay"
    fixture = {
        "fixture": name,
        "recipe": (
            f"{spec['fixture']} with rows {spec['rows']} replaced by the committed "
            f"{spec['source_platform']} values (sha256 {spec['values_sha256']})"
        ),
        "identity_sha256": _identity(stored, queries),
        "input_hashes": _input_hashes(stored, queries),
        "top_k": top_k,
        "backends": {
            backend: _rows(tmp_path, name, backend, stored, queries, top_k) for backend in BACKENDS
        },
    }
    assert fixture["identity_sha256"] == spec["source_fixture_identity_sha256"]
    target = os.environ.get(EXPORT_VARIABLE)
    if not target:
        return
    directory = Path(target)
    directory.mkdir(parents=True, exist_ok=True)
    system = platform.system().lower()
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    export = {
        "schema": "r4-distances/1",
        "commit": _commit(),
        "worktree_clean": _worktree_clean(),
        "environment": environment(),
        "tau": TAU,
        "replay_rows_sha256": spec["values_sha256"],
        "row_fields": [
            "query",
            "rank",
            "chunk_id",
            "store_distance_hex",
            "reference_distance_hex",
            "reference_kth_distance_hex",
        ],
        "reproduce": (
            f"{EXPORT_VARIABLE}=<dir> python -m scripts.run_pytest --target "
            "tests/test_document_index_r4_replay.py; python -m scripts.document_index_r4_compare "
            "<r4-replay-windows.json> <r4-replay-linux.json>"
        ),
        "fixtures": [fixture],
    }
    (directory / f"r4-replay-{system}-py{version}.json").write_text(
        json.dumps(export, indent=1), encoding="utf-8"
    )
