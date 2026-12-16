"""R4 cross-platform evidence: store and reference distances for the frozen R1 fixtures.

Contract section 7, R4: on Windows and Linux each platform satisfies R1 against the same reference,
and the two platforms' distances differ by at most 2τ. Every run checks R1 on the exported fixtures.
When ``DOCUMENT_INDEX_R4_EXPORT`` names a directory, the exact distances (``float.hex``) are also
written there as ``r4-<system>-py<major>.<minor>.json`` for
``scripts/document_index_r4_compare.py``.

The fixtures repeat the seeded recipes of ``test_r1_every_query_matches_the_float64_reference``
(64 and 384 dimensions) and ``test_r1_and_streamed_equality_at_1024_dimensions``. Only synthetic
vectors and a fixed synthetic key are used; nothing else leaves the test.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from scripts.document_index_benchmark import environment
from src.documents.chunker import DocumentChunk
from src.documents.sqlite_index import VectorCache
from tests.document_index_support import (
    TAU,
    LookupEmbedder,
    check_r1,
    chunks_for,
    open_store,
    reference,
)

EXPORT_VARIABLE = "DOCUMENT_INDEX_R4_EXPORT"
KEY = bytes(range(32))  # fixed synthetic key; not a secret
BACKENDS = {"sqlite": None, "sqlite-keyed": KEY}


def _clustered(rng: np.random.Generator, n: int, d: int) -> np.ndarray:
    centres = rng.standard_normal((8, d))
    return centres[rng.integers(0, 8, n)] + 0.05 * rng.standard_normal((n, d))


def _fixtures() -> Iterator[tuple[str, str, np.ndarray, dict[str, np.ndarray], int]]:
    """(name, recipe, stored vectors, queries, top_k), generated exactly as the R1 tests do."""
    for dimensions in (64, 384):
        for shape in ("random", "clustered"):
            rng = np.random.default_rng(dimensions + len(shape))
            stored = (
                rng.standard_normal((400, dimensions))
                if shape == "random"
                else _clustered(rng, 400, dimensions)
            )
            queries = {}
            for trial in range(25):
                queries[f"q{trial}"] = (
                    rng.standard_normal(dimensions) if shape == "random" else stored[trial] + 0.01
                )
            recipe = (
                f"default_rng({dimensions}+len({shape!r})), 400x{dimensions} {shape}, 25 queries"
            )
            yield f"r1-{dimensions}-{shape}", recipe, stored, queries, 50
    rng = np.random.default_rng(1024)
    stored = rng.standard_normal((1_500, 1_024))
    for position in (3, 511, 512, 1_234, 1_499):
        stored[position] = stored[3]
    queries = {
        f"q{trial}": stored[(trial * 97) % 1_500] + 0.3 * rng.standard_normal(1_024)
        for trial in range(12)
    }
    queries["tie"] = stored[3] + 0.001
    recipe = "default_rng(1024), 1500x1024, duplicates at 3/511/512/1234/1499, 12 queries + tie"
    yield "r1-1024-streamed", recipe, stored, queries, 40


def _identity(stored: np.ndarray, queries: dict[str, np.ndarray]) -> str:
    digest = hashlib.sha256(np.ascontiguousarray(stored, dtype="<f8").tobytes())
    for name in sorted(queries):
        digest.update(name.encode())
        digest.update(np.ascontiguousarray(queries[name], dtype="<f8").tobytes())
    return digest.hexdigest()


def _commit() -> str:
    if os.environ.get("GITHUB_SHA"):
        return os.environ["GITHUB_SHA"]
    try:
        return subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[1]), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _worktree_clean() -> bool | None:
    try:
        status = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[1]), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return not status.strip()


def _rows(
    tmp_path: Path, name: str, backend: str, stored: np.ndarray, queries: dict, top_k: int
) -> list[list[Any]]:
    embedder = LookupEmbedder()
    chunks = [
        DocumentChunk(id=c.id, text=c.text, metadata={**c.metadata, "_id": c.id})
        for c in chunks_for(stored, embedder)
    ]
    ids = [c.id for c in chunks]
    path = tmp_path / f"{name}-{backend}" / "index.sqlite3"
    store = open_store(path, embedder, cache=VectorCache(256), key=BACKENDS[backend])
    store.replace_chunks(chunks)
    rows: list[list[Any]] = []
    try:
        for query_name, vector in queries.items():
            embedder.vectors[query_name] = vector
            result: list[tuple[str, float]] = []
            for chunk in store.query(query_name, top_k=top_k):
                assert chunk.distance is not None
                result.append((str(chunk.metadata["_id"]), chunk.distance))
            ref = reference(stored, vector, ids)
            check_r1(result, ref, top_k)
            ref_distance = dict(ref)
            kth = ref[min(top_k, len(ref)) - 1][1]
            for rank, (chunk_id, distance) in enumerate(result):
                rows.append(
                    [
                        query_name,
                        rank,
                        chunk_id,
                        float(distance).hex(),
                        float(ref_distance[chunk_id]).hex(),
                        float(kth).hex(),
                    ]
                )
    finally:
        store.close()
    return rows


def test_r4_export_of_frozen_r1_fixtures(tmp_path: Path) -> None:
    fixtures = []
    for name, recipe, stored, queries, top_k in _fixtures():
        fixtures.append(
            {
                "fixture": name,
                "recipe": recipe,
                "identity_sha256": _identity(stored, queries),
                "top_k": top_k,
                "backends": {
                    backend: _rows(tmp_path, name, backend, stored, queries, top_k)
                    for backend in BACKENDS
                },
            }
        )
    assert len(fixtures) == 5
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
            "tests/test_document_index_r4_export.py; python -m scripts.document_index_r4_compare "
            "<windows.json> <linux.json>"
        ),
        "fixtures": fixtures,
    }
    (directory / f"r4-{system}-py{version}.json").write_text(
        json.dumps(export, indent=1), encoding="utf-8"
    )


def _export(rows: list[list[Any]], identity: str = "x") -> dict[str, Any]:
    return {
        "schema": "r4-distances/1",
        "commit": "c",
        "environment": {"platform": "p"},
        "tau": TAU,
        "fixtures": [
            {"fixture": "f", "identity_sha256": identity, "top_k": 2, "backends": {"sqlite": rows}}
        ],
    }


def _row(query: str, chunk: str, store: float, ref: float, kth: float = 0.5) -> list[Any]:
    return [query, 0, chunk, store.hex(), ref.hex(), kth.hex()]


def test_r4_compare_passes_within_2tau_and_detects_drift() -> None:
    from scripts.document_index_r4_compare import compare

    base = [_row("q", "a", 0.25, 0.25), _row("q", "b", 0.5, 0.5)]
    near = [_row("q", "a", 0.25 + 0.9 * TAU, 0.25), _row("q", "b", 0.5 - 0.9 * TAU, 0.5)]
    assert compare(_export(base), _export(near))["r4"] == "pass"

    beyond_tau = [_row("q", "a", 0.25 + 1.5 * TAU, 0.25), _row("q", "b", 0.5, 0.5)]
    assert compare(_export(base), _export(beyond_tau))["r4"] == "fail"  # R1 on one side

    drifted_ref = [_row("q", "a", 0.25 + 2.5 * TAU, 0.25 + 2.5 * TAU), _row("q", "b", 0.5, 0.5)]
    result = compare(_export(base), _export(drifted_ref))
    assert result["r4"] == "fail" and "|a-b|" in result["violations"][0]

    assert compare(_export(base), _export(base, identity="y"))["r4"] == "fail"

    far_member = [_row("q", "a", 0.25, 0.25), _row("q", "c", 0.9, 0.9)]
    assert compare(_export(base), _export(far_member))["r4"] == "fail"


@pytest.mark.parametrize("backend", sorted(BACKENDS))
def test_r4_rows_are_deterministic_within_one_platform(tmp_path: Path, backend: str) -> None:
    name, _, stored, queries, top_k = next(_fixtures())
    first = _rows(tmp_path / "a", name, backend, stored, queries, top_k)
    second = _rows(tmp_path / "b", name, backend, stored, queries, top_k)
    assert first == second
