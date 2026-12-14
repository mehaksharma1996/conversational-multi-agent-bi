"""The one place that turns server configuration into a document index (ADR 0027, SEC-2 S2).

Every caller (API, Streamlit, MCP, evaluation, benchmarks) builds its store here, so backend
choice, directory layout, scope and the encryption requirement are decided once:

- ``chroma`` keeps today's ``vectorstore/`` directory (the ADR 0021 waiver still applies to it until
  SEC-2 S4); ``sqlite`` uses ``docindex/index.sqlite3``. The two names never overlap, so the new
  backend can never open, overwrite or delete a Chroma directory, and an index recorded for one
  backend is never read as the other.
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
from src.documents.vector_store import DEFAULT_COLLECTION_NAME, ChromaDocumentStore

DOCUMENT_INDEX_BACKENDS: Final = ("chroma", "sqlite", "pgvector")
CHROMA_DIRECTORY: Final = "vectorstore"
SQLITE_DIRECTORY: Final = "docindex"
SQLITE_FILENAME: Final = "index.sqlite3"

DocumentIndexStore = ChromaDocumentStore | PgvectorDocumentStore | SqliteDocumentStore


def index_directory(root: Path, backend: str) -> Path:
    """The backend's directory directly under one workspace or session directory.

    The result must resolve to a direct child of ``root``: a ``docindex`` or ``vectorstore``
    entry that is a link to somewhere else fails closed instead of being followed.
    """
    if backend == "sqlite":
        name = SQLITE_DIRECTORY
    elif backend in ("chroma", "pgvector"):
        name = CHROMA_DIRECTORY  # pgvector keeps no files; the directory is unchanged from today
    else:
        raise ValueError("Unknown document index backend.")
    base = root.resolve()
    target = (root / name).resolve()
    if target.parent != base or target.name != name:
        raise ValueError("The document index directory is outside its workspace.")
    return target


def sqlite_index_path(directory: Path) -> Path:
    return directory / SQLITE_FILENAME


def index_cache_attributes(cache: VectorCache | None = None) -> dict[str, int | float | None]:
    """The vector cache's counters and gauges as allowlisted telemetry attributes.

    Only the content-free values of ``VectorCache.stats()`` (contract section 5.1, item 13) are
    mapped; ``peak_bytes`` and anything else the stats might gain are not reported.
    """
    stats = (cache or get_vector_cache()).stats()
    attributes: dict[str, int | float | None] = {
        "index_cache_hits": stats["hits"],
        "index_cache_misses": stats["misses"],
        "index_cache_loads": stats["loads"],
        "index_cache_evictions": stats["evictions"],
        "index_cache_admission_rejected": stats["admission_rejected"],
        "index_cache_load_ms": stats["load_ms"],
        "index_cache_bytes_in_use": stats["bytes_in_use"],
        "index_cache_entries": stats["entries"],
        "index_cache_ceiling_bytes": stats["ceiling_bytes"],
    }
    for reason, count in stats["invalidations"].items():
        attributes[f"index_cache_invalidations_{reason}"] = count
    return attributes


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
    collection_name: str = DEFAULT_COLLECTION_NAME,
    pgvector_connect: Callable[[], object] | None = None,
    pgvector_auto_migrate: bool = False,
    cache: VectorCache | None = None,
    index_file: Path | None = None,
) -> DocumentIndexStore:
    """Open the configured backend's store.

    ``read_only`` is enforced by the sqlite store (``mode=ro``; writes raise ``PermissionError``).
    Chroma has no read-only mode: its read-only callers (MCP) expose no write operation, as
    before. ``encryption_key`` and ``encryption_required`` apply to the sqlite backend; Chroma
    stays unencrypted under the ADR 0021 waiver until SEC-2 S4, and pgvector is unchanged.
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
    if backend == "chroma":
        return ChromaDocumentStore(
            persist_dir=directory, embedder=embedder, collection_name=collection_name
        )
    raise ValueError("Unknown document index backend.")
