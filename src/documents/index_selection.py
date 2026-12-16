"""The one place that turns server configuration into a document index (ADR 0027, SEC-2 S2).

Every caller (API, Streamlit, MCP, evaluation, benchmarks) builds its store here, so backend
choice, directory layout, scope and the encryption requirement are decided once:

- ``sqlite`` (the default since SEC-2 S4) uses ``docindex/index.sqlite3``. The Chroma backend was
  removed in SEC-2 S5: a retired Chroma ``vectorstore/`` directory is only ever detected as legacy
  by name (:func:`legacy_chroma_index_present`), never opened. The two names never overlap, so the
  sqlite backend can never open, overwrite or delete a Chroma directory.
- ``encryption_required`` reaches ``SqliteDocumentStore``, which refuses to construct without a key
  (``index_key_required``) and creates no file.
- An unknown backend fails closed.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from src.documents.embedding import TextEmbedder
from src.documents.pgvector_store import PgvectorDocumentStore
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache, get_vector_cache

DOCUMENT_INDEX_BACKENDS: Final = ("sqlite", "pgvector")
# The retired Chroma backend's directory: detected as legacy by name, never opened (SEC-2 S5).
# pgvector keeps the same directory name and writes no files.
CHROMA_DIRECTORY: Final = "vectorstore"
SQLITE_DIRECTORY: Final = "docindex"
SQLITE_FILENAME: Final = "index.sqlite3"
LEGACY_CHROMA_FILENAME: Final = "chroma.sqlite3"

DocumentIndexStore = PgvectorDocumentStore | SqliteDocumentStore


def index_directory(root: Path, backend: str) -> Path:
    """The backend's directory directly under one workspace or session directory.

    The result must resolve to a direct child of ``root``: a ``docindex`` or ``vectorstore``
    entry that is a link to somewhere else fails closed instead of being followed.
    """
    if backend == "sqlite":
        name = SQLITE_DIRECTORY
    elif backend == "pgvector":
        name = CHROMA_DIRECTORY  # pgvector keeps no files; the directory name is unchanged
    else:
        raise ValueError("Unknown document index backend.")
    base = root.resolve()
    target = (root / name).resolve()
    if target.parent != base or target.name != name:
        raise ValueError("The document index directory is outside its workspace.")
    return target


def sqlite_index_path(directory: Path) -> Path:
    return directory / SQLITE_FILENAME


def legacy_chroma_index_present(root: Path) -> bool:
    """True when ``root`` holds a Chroma ``vectorstore/`` index and no SQLite index (SEC-2 S4).

    This is the contract's directory test for a legacy workspace or session (section 11). It reads
    names and file existence only: it never imports chromadb and never opens or reads a file.
    """
    legacy = root / CHROMA_DIRECTORY / LEGACY_CHROMA_FILENAME
    current = root / SQLITE_DIRECTORY / SQLITE_FILENAME
    return legacy.is_file() and not current.is_file()


CacheMetricLabels = tuple[tuple[str, str], ...]

# Process-wide, cross-tenant aggregates: exposed as service-level metrics (``/metrics``), never on
# a tenant's request span. Every label value is a code-defined token.
INDEX_CACHE_OPERATIONS: Final = ("hits", "misses", "loads", "evictions", "admission_rejected")


def index_cache_metric_samples(
    cache: VectorCache | None = None,
) -> dict[str, dict[CacheMetricLabels, float]]:
    """The vector cache's content-free counters and gauges as scrape-time metric samples.

    Only the values of ``VectorCache.stats()`` named in contract section 5.1, item 13 are mapped,
    with fixed label values; ``peak_bytes`` and anything else the stats might gain are not
    reported. The cache is read at call time, so a reconfigured process cache is followed.
    """
    stats = (cache or get_vector_cache()).stats()
    samples: dict[str, dict[CacheMetricLabels, float]] = {
        "operations": {
            (("operation", name),): float(stats[name]) for name in INDEX_CACHE_OPERATIONS
        },
        "invalidations": {
            (("reason", reason),): float(count)
            for reason, count in sorted(stats["invalidations"].items())
        },
        "bytes": {
            (("state", "in_use"),): float(stats["bytes_in_use"]),
            (("state", "ceiling"),): float(stats["ceiling_bytes"]),
        },
        "entries": {(): float(stats["entries"])},
        "last_load_ms": {} if stats["load_ms"] is None else {(): float(stats["load_ms"])},
    }
    return samples


def open_document_index(
    backend: str,
    *,
    directory: Path,
    embedder: TextEmbedder,
    embedding_model: str,
    scope: str | None,
    encryption_key: bytes | None = None,
    encryption_required: bool = False,
    read_only: bool = False,
    pgvector_connect: Callable[[], object] | None = None,
    pgvector_auto_migrate: bool = False,
    cache: VectorCache | None = None,
    index_file: Path | None = None,
) -> DocumentIndexStore:
    """Open the configured backend's store.

    ``read_only`` is enforced by the sqlite store (``mode=ro``; writes raise ``PermissionError``).
    ``encryption_key`` and ``encryption_required`` apply to the sqlite backend, the default since
    SEC-2 S4; pgvector is unchanged. ``chroma`` is an unknown backend since SEC-2 S5.
    ``index_file`` is only for an operator-configured read-only file (MCP); application writers
    always use ``docindex/index.sqlite3`` under a server-derived directory.
    """
    if backend == "sqlite":
        if not scope:
            raise ValueError("The sqlite document index needs an index scope.")
        if index_file is not None and not read_only:
            raise ValueError("An operator-named index file is opened read-only only.")
        return SqliteDocumentStore(
            index_file if index_file is not None else sqlite_index_path(directory),
            embedder,
            scope=scope,
            embedding_model=embedding_model,
            encryption_key=encryption_key,
            encryption_required=encryption_required,
            read_only=read_only,
            cache=cache,
        )
    if backend == "pgvector":
        if pgvector_connect is None or not scope:
            raise ValueError("The pgvector backend needs a connection factory and an index scope.")
        return PgvectorDocumentStore(
            pgvector_connect, scope, embedder, auto_migrate=pgvector_auto_migrate
        )
    raise ValueError("Unknown document index backend.")
