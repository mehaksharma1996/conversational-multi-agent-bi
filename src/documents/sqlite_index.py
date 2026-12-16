"""Exact-search document index in one SQLite (or SQLCipher) file per workspace (ADR 0027).

This is SEC-2 S1: the store and its process-wide vector cache. No caller constructs it yet; SEC-2
S2 adds the selector. The implementation contract is
``docs/architecture/local-exact-document-index.md``; section numbers below refer to it.

Summary of the guarantees:

* **Storage (section 2).** Chunk text, canonical JSON metadata and little-endian float32 unit
  vectors live in one file with an ``index_meta`` header. ``content_digest`` covers the header and,
  in position order, every row's position, id, filename, text, metadata and vector bytes, with a
  length-prefixed encoding. It detects corruption. It is unkeyed, so it is not authentication:
  someone able to rewrite the file can rewrite the digest too. On keyed files SQLCipher's page
  HMAC is what resists tampering.
* **Search (section 3).** ``distance = 1 - dot(q̂, v̂)`` in float32, computed by a per-row kernel
  (``vecdot``: one dot product per row, never a blocked BLAS product) whose result for a row does
  not depend on its neighbours, block or buffer alignment, so identical vectors tie bitwise and
  the cached and streamed paths agree bitwise. Ties are broken by position. The filename filter
  is applied before ranking.
* **Transactions (section 5).** A replacement embeds and validates first, then deletes and inserts
  every row and rewrites the header in one ``BEGIN IMMEDIATE`` transaction. Readers see a whole
  generation or the previous one. Every operation that touches a file runs under one
  process-wide lock per file. Scoring a pinned cache entry touches no file, so it runs outside
  that lock; the rows are then fetched in a new read transaction that must see the same index
  identity and generation, or the call is redone entirely under the lock (S3, P8).
* **Cache (section 5.1).** Decoded matrices are cached under an exact key that includes the file's
  random ``index_id`` and ``generation``, inside one accounted byte ceiling. The writer never
  inserts; a reader inserts only committed data it loaded itself, and only if the file was not
  invalidated or retired meanwhile. When the ceiling cannot admit a load, the call streams the
  file in fixed blocks instead.
* **Keys and failures (sections 6 and 8).** Keyed files open only through
  ``src.storage.encrypted_sqlite.connect``; there is never a plaintext fallback. Failures raise
  ``DocumentIndexError`` with a fixed category and the original exception chained. Logs carry the
  category, the exception class and the SQLite error code only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import chain, repeat
from json.scanner import make_scanner
from pathlib import Path
from typing import Any, Final

import numpy as np
import numpy.typing as npt

from src.documents.chunker import DocumentChunk
from src.documents.embedding import (
    ArrayTextEmbedder,
    TextEmbedder,
    embedding_matrix,
    is_array_native,
    validate_embedding_batch,
)
from src.documents.index_types import (
    DEFAULT_EMBEDDING_BATCH_SIZE,
    DocumentIndexError,
    IndexGenerationChanged,
    RetrievedChunk,
    metadata_matches,
)
from src.documents.lexical import BM25Index
from src.storage import encrypted_sqlite

logger = logging.getLogger(__name__)

FORMAT_VERSION: Final = 1
DTYPE: Final = "float32"
_ONE_QUERY_VECTOR: Final = "The embedder must return exactly one query vector."
BYTE_ORDER: Final = "little"
METRIC: Final = "cosine"
NORMALIZATION: Final = "l2"
STATE_ACTIVE: Final = "active"
STATE_RETIRED: Final = "retired"

DEFAULT_CACHE_MAX_MB: Final = 256
MIN_CACHE_MAX_MB: Final = 32
MAX_CACHE_MAX_MB: Final = 4096
SCAN_BLOCK_ROWS: Final = 512
_WRITE_BLOCK_ROWS: Final = 128
# SQLite page cache per store connection, in KiB (``PRAGMA cache_size`` takes it negated).
PAGE_CACHE_KIB: Final = 256
MAX_DIMENSIONS: Final = 8192
_FETCH_BATCH: Final = 500
_NORM_TOLERANCE: Final = 1e-3
_SQLITE_MAGIC: Final = b"SQLite format 3\x00"
_SCOPE = re.compile(r"[A-Za-z0-9_./:-]{1,200}")
_MODEL = re.compile(r"[^\x00-\x1f]{1,300}")

# SQLite primary result codes that describe a temporary resource condition, not a bad file.
_TRANSIENT_CODES: Final = frozenset({5, 6, 7, 10, 13})  # BUSY, LOCKED, NOMEM, IOERR, FULL
_SQLITE_NOTADB: Final = 26

_SCHEMA: Final = (
    "CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT",
    "CREATE TABLE chunks ("
    " position INTEGER PRIMARY KEY,"
    " chunk_id TEXT NOT NULL UNIQUE,"
    " filename TEXT,"
    " content TEXT NOT NULL,"
    " metadata TEXT NOT NULL,"
    " embedding BLOB NOT NULL"
    ") STRICT",
    "CREATE INDEX chunks_filename ON chunks(filename)",
)
_META_KEYS: Final = (
    "format_version",
    "scope",
    "embedding_model",
    "dimensions",
    "dtype",
    "byte_order",
    "metric",
    "normalization",
    "chunk_count",
    "content_digest",
    "generation",
    "index_id",
    "state",
    "created_at",
    "replaced_at",
)
# Every header value except the digest itself and the timestamps, in a fixed order.
_DIGEST_META_KEYS: Final = (
    "format_version",
    "index_id",
    "scope",
    "embedding_model",
    "dimensions",
    "dtype",
    "byte_order",
    "metric",
    "normalization",
    "chunk_count",
    "generation",
    "state",
)
_DIGEST_DOMAIN: Final = b"sec2-document-index-digest-v1"

_SELECT_ROWS: Final = (
    "SELECT position, chunk_id, filename, content, metadata, embedding FROM chunks "
    "ORDER BY position"
)
_INSERT_ROW: Final = (
    "INSERT INTO chunks (position, chunk_id, filename, content, metadata, embedding) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)


def _database_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [sqlite3.DatabaseError]
    try:
        from sqlcipher3 import dbapi2 as sqlcipher
    except ImportError:  # pragma: no cover - sqlcipher3 is in both lockfiles
        return tuple(types)
    types.append(sqlcipher.DatabaseError)
    return tuple(types)


_DATABASE_ERRORS: Final = _database_error_types()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _error_code(exc: BaseException) -> int | None:
    code = getattr(exc, "sqlite_errorcode", None)
    return int(code) if isinstance(code, int) else None


def _log_failure(category: str, exc: BaseException | None) -> None:
    code = _error_code(exc) if exc is not None else None
    logger.warning(
        "document_index_failure category=%s exception=%s sqlite_code=%s",
        category,
        type(exc).__name__ if exc is not None else "none",
        code if code is not None else "none",
    )


def _failure(category: str, exc: BaseException | None = None) -> DocumentIndexError:
    _log_failure(category, exc)
    return DocumentIndexError(category)


# --- canonical encoding ----------


def _frame(digest: Any, data: bytes) -> None:
    digest.update(len(data).to_bytes(8, "big"))
    digest.update(data)


def _digest_start(meta: _Meta) -> Any:
    digest = hashlib.sha256()
    _frame(digest, _DIGEST_DOMAIN)
    values = meta.as_strings()
    for key in _DIGEST_META_KEYS:
        _frame(digest, key.encode("utf-8"))
        _frame(digest, values[key].encode("utf-8"))
    return digest


def _digest_row(
    digest: Any,
    position: int,
    chunk_id: str,
    filename: str | None,
    content: str,
    metadata: str,
    embedding: bytes,
) -> None:
    # The same length-prefixed byte stream as ``_frame`` per field, hashed in one ``update``:
    # identical digest, far fewer interpreter calls per row, and hashlib releases the GIL for
    # buffers this size (SEC-2 S2 profiling of P13; contract section 2 framing unchanged).
    parts = (
        b"row",
        position.to_bytes(8, "big"),
        chunk_id.encode("utf-8"),
        b"\x00" if filename is None else b"\x01" + filename.encode("utf-8"),
        content.encode("utf-8"),
        metadata.encode("utf-8"),
        embedding,
    )
    digest.update(b"".join(len(part).to_bytes(8, "big") + part for part in parts))


_LENGTH_PREFIX: Final = np.dtype(">u8")
_ROW_HEAD: Final = np.dtype([("position", ">u8"), ("id_length", ">u8")])
_ROW_TAG: Final = (3).to_bytes(8, "big") + b"row" + (8).to_bytes(8, "big")
_NO_FILENAME: Final = (1).to_bytes(8, "big") + b"\x00"


def _length_prefixes(lengths: list[int]) -> list[bytes]:
    """8-byte big-endian prefixes as bytes objects, built in NumPy (``V8`` keeps NUL bytes)."""
    prefixes: list[bytes] = np.asarray(lengths, dtype=_LENGTH_PREFIX).view("V8").tolist()
    return prefixes


def _digest_block(
    digest: Any,
    positions: Sequence[int],
    chunk_ids: Sequence[str],
    filenames: Sequence[str | None],
    contents: Sequence[str],
    metadatas: Sequence[str],
    embeddings: Sequence[bytes],
    width: int,
) -> None:
    """Feed a block of rows to the digest: the exact ``_digest_row`` stream, built column-wise.

    Every field is produced by C-level ``map``/``zip`` over a column and hashed in one ``update``
    (hashlib releases the GIL for it), so a cache reload spends little time holding the GIL
    (SEC-2 S3, P13). ``test_the_stored_digest_matches_an_independent_framing`` pins the bytes.
    """
    ids = list(map(str.encode, chunk_ids))
    bodies = list(map(str.encode, contents))
    metas = list(map(str.encode, metadatas))
    head: npt.NDArray[np.void] = np.empty(len(ids), dtype=_ROW_HEAD)
    head["position"] = positions
    head["id_length"] = list(map(len, ids))
    named: dict[str | None, bytes] = {}
    for name in set(filenames):
        if name is None:
            named[None] = _NO_FILENAME
        else:
            raw = name.encode("utf-8")
            named[name] = (len(raw) + 1).to_bytes(8, "big") + b"\x01" + raw
    digest.update(
        b"".join(
            chain.from_iterable(
                zip(
                    repeat(_ROW_TAG),
                    head.view("V16").tolist(),
                    ids,
                    map(named.__getitem__, filenames),
                    _length_prefixes(list(map(len, bodies))),
                    bodies,
                    _length_prefixes(list(map(len, metas))),
                    metas,
                    repeat(width.to_bytes(8, "big")),
                    embeddings,
                )
            )
        )
    )


# The C scanner behind ``json.loads`` (typeshed types its argument as the scanner context).
_SCAN_JSON: Final[Callable[[str, int], tuple[Any, int]]] = make_scanner(
    json.JSONDecoder()  # type: ignore[arg-type]
)


def _metadata_matches(metadatas: Sequence[str], filenames: Sequence[str | None]) -> bool:
    """Every metadata is one JSON object whose ``filename`` equals the column (section 5.1, item 8).

    The fast path runs the C JSON scanner over the column and accepts only a value that spans the
    whole string. Anything else (whitespace, extra data, a decode error) is decided row by row by
    ``json.loads``, so the accepted and rejected inputs are exactly those of ``json.loads``. A
    ``ValueError`` propagates to the caller, which maps it to ``index_unreadable``.
    """
    try:
        scanned = list(map(_SCAN_JSON, metadatas, repeat(0)))
    except (StopIteration, ValueError):
        scanned = None
    if scanned is not None:
        objects, ends = zip(*scanned, strict=True)
        if ends == tuple(map(len, metadatas)) and set(map(type, objects)) <= {dict}:
            return list(map(dict.get, objects, repeat("filename"))) == list(filenames)
    for text, filename in zip(metadatas, filenames, strict=True):
        parsed = json.loads(text)
        if not isinstance(parsed, dict) or parsed.get("filename") != filename:
            return False
    return True


def canonical_metadata(metadata: object) -> str:
    """Sorted-key compact JSON; rejects non-string keys, NaN, infinity and non-JSON values."""
    if not isinstance(metadata, dict) or not all(isinstance(key, str) for key in metadata):
        raise ValueError("Chunk metadata must be a mapping with string keys.")
    for value in metadata.values():
        if value is not None and not isinstance(value, str | int | float | bool):
            raise ValueError("Chunk metadata values must be strings, numbers, booleans or null.")
    return json.dumps(
        metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _metadata_block(records: list[dict[str, str | int]]) -> Iterator[str]:
    """Encode flat objects together, retaining the scalar validator for unusual input."""
    if set(map(type, chain.from_iterable(records))) <= {str} and set(
        map(type, chain.from_iterable(map(dict.values, records)))
    ) <= {str, int, bool, type(None)}:
        # JSON escapes literal CR and LF inside strings. Only the array's object boundaries
        # can contain }<comma><LF>{ since values are scalars. Mark those with CR, then drop
        # the remaining separator LFs to recover compact JSON, including for empty objects.
        try:
            encoded = json.dumps(
                records,
                sort_keys=True,
                separators=(",\n", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except ValueError:
            # An oversized integer must not mask a validation error in an earlier row.
            pass
        else:
            return iter(encoded[1:-1].replace("},\n{", "}\r{").replace("\n", "").split("\r"))
    return map(canonical_metadata, records)


def normalize_rows(vectors: npt.ArrayLike) -> npt.NDArray[np.float32]:
    """L2-normalise in float64 and store as little-endian float32; zero rows stay zero."""
    matrix = np.asarray(vectors, dtype=np.float64)
    if matrix.ndim != 2:
        raise ValueError("Embeddings must form a two-dimensional array.")
    if not np.isfinite(matrix).all():
        raise ValueError("Embeddings must be finite numbers.")
    norms = np.sqrt(np.einsum("ij,ij->i", matrix, matrix))
    safe = np.where(norms > 0.0, norms, 1.0)
    # Keep the division in float64 and round only on output. NumPy buffers the cast
    # without materializing a second float64 matrix (39 MiB at 5,000 x 1,024).
    normalized: npt.NDArray[np.float32] = np.empty(matrix.shape, dtype="<f4")
    np.divide(matrix, safe[:, None], dtype=np.float64, out=normalized)
    return normalized


def score_rows(
    rows: npt.NDArray[np.float32], query: npt.NDArray[np.float32]
) -> npt.NDArray[np.float32]:
    """Cosine distance per row: a per-row kernel, so a row's result never depends on its block.

    ``vecdot`` computes one dot product per row. A BLAS matrix-vector product is faster but its
    result for a row depends on the block and alignment it is computed in (measured in SEC-2 S3),
    which would break bitwise agreement between the cached and streamed paths.
    """
    dots = np.vecdot(rows, query)
    return np.subtract(np.float32(1.0), dots, dtype=np.float32)


# --- header ----------


@dataclass(frozen=True)
class _Meta:
    format_version: int
    scope: str
    embedding_model: str
    dimensions: int
    dtype: str
    byte_order: str
    metric: str
    normalization: str
    chunk_count: int
    content_digest: str
    generation: int
    index_id: str
    state: str
    created_at: str
    replaced_at: str

    def as_strings(self) -> dict[str, str]:
        return {key: str(getattr(self, key)) for key in _META_KEYS}

    @classmethod
    def parse(cls, raw: dict[str, str]) -> _Meta:
        if set(raw) != set(_META_KEYS):
            raise ValueError("index_meta keys")

        def integer(key: str) -> int:
            value = raw[key]
            if not (value.isascii() and value.isdigit()):
                raise ValueError("index_meta integer")
            return int(value)

        return cls(
            format_version=integer("format_version"),
            scope=raw["scope"],
            embedding_model=raw["embedding_model"],
            dimensions=integer("dimensions"),
            dtype=raw["dtype"],
            byte_order=raw["byte_order"],
            metric=raw["metric"],
            normalization=raw["normalization"],
            chunk_count=integer("chunk_count"),
            content_digest=raw["content_digest"],
            generation=integer("generation"),
            index_id=raw["index_id"],
            state=raw["state"],
            created_at=raw["created_at"],
            replaced_at=raw["replaced_at"],
        )


# --- process-wide lock registry ----------


class _PathRegistry:
    """One ``RLock`` per resolved index path, and a count of open stores per path."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}
        self._open: dict[str, int] = {}

    def lock_for(self, path_key: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(path_key, threading.RLock())

    def opened(self, path_key: str) -> None:
        with self._guard:
            self._open[path_key] = self._open.get(path_key, 0) + 1

    def closed(self, path_key: str) -> bool:
        """Record a close; return True when no store for the path is still open."""
        with self._guard:
            remaining = self._open.get(path_key, 0) - 1
            if remaining <= 0:
                self._open.pop(path_key, None)
                return True
            self._open[path_key] = remaining
            return False


_REGISTRY = _PathRegistry()


# --- vector cache ----------

CacheKey = tuple[str, str, str, int, str, int, int]
_INVALIDATION_REASONS: Final = frozenset(
    {"replace", "reset", "retire", "commit_unknown", "integrity", "close"}
)


@dataclass
class CacheEntry:
    key: CacheKey
    matrix: npt.NDArray[np.float32]
    positions: npt.NDArray[np.int64]
    codes: npt.NDArray[np.int32]
    filenames: dict[str, int]
    keyed: bool
    nbytes: int
    references: int = 0
    resident: bool = False

    @property
    def path_key(self) -> str:
        return self.key[0]


@dataclass
class _Reservation:
    path_key: str
    nbytes: int
    invalidations: int


_Ranked = tuple[npt.NDArray[np.int64], npt.NDArray[np.float32], dict[int, tuple[str, dict]]]
_EMPTY_RANKED: Final[_Ranked] = (np.empty(0, np.int64), np.empty(0, np.float32), {})


def validate_cache_max_mb(max_mb: int) -> int:
    if isinstance(max_mb, bool) or not isinstance(max_mb, int):
        raise ValueError("DOCUMENT_INDEX_CACHE_MAX_MB must be an integer.")
    if not MIN_CACHE_MAX_MB <= max_mb <= MAX_CACHE_MAX_MB:
        raise ValueError(
            f"DOCUMENT_INDEX_CACHE_MAX_MB must be between {MIN_CACHE_MAX_MB} and "
            f"{MAX_CACHE_MAX_MB}."
        )
    return max_mb


class VectorCache:
    """Process-wide, bounded LRU cache of decoded index matrices (contract section 5.1).

    Accounted bytes are resident entries, reservations for loads in progress, and evicted entries
    still referenced by an in-flight call. They never exceed ``ceiling_bytes``. Nothing here
    touches SQLite, holds text, or is ever written to disk.
    """

    def __init__(self, max_mb: int = DEFAULT_CACHE_MAX_MB) -> None:
        self.ceiling_bytes = validate_cache_max_mb(max_mb) * 1024 * 1024
        self._lock = threading.Lock()
        self._entries: OrderedDict[CacheKey, CacheEntry] = OrderedDict()
        self._resident_bytes = 0
        self._detached_bytes = 0
        self._reserved_bytes = 0
        self._peak_bytes = 0
        self._invalidations: dict[str, int] = {}
        self._retired: set[tuple[str, str]] = set()
        self._counters = {
            "hits": 0,
            "misses": 0,
            "loads": 0,
            "evictions": 0,
            "admission_rejected": 0,
        }
        self._invalidation_counts = dict.fromkeys(sorted(_INVALIDATION_REASONS), 0)
        self._last_load_ms: float | None = None

    # accounting
    @property
    def bytes_in_use(self) -> int:
        with self._lock:
            return self._in_use()

    def _in_use(self) -> int:
        return self._resident_bytes + self._detached_bytes + self._reserved_bytes

    def _note_peak(self) -> None:
        self._peak_bytes = max(self._peak_bytes, self._in_use())

    def stats(self) -> dict[str, Any]:
        """Content-free counters and gauges only (section 5.1, item 13)."""
        with self._lock:
            return {
                **self._counters,
                "invalidations": dict(self._invalidation_counts),
                "load_ms": self._last_load_ms,
                "bytes_in_use": self._in_use(),
                "peak_bytes": self._peak_bytes,
                "entries": len(self._entries),
                "ceiling_bytes": self.ceiling_bytes,
            }

    # lookup and admission
    def lookup(self, key: CacheKey) -> CacheEntry | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._counters["misses"] += 1
                return None
            self._entries.move_to_end(key)
            entry.references += 1
            self._counters["hits"] += 1
            return entry

    def reserve(self, path_key: str, nbytes: int) -> _Reservation | None:
        """Reserve ``nbytes`` before allocating, evicting unreferenced LRU entries as needed."""
        with self._lock:
            if nbytes > self.ceiling_bytes:
                self._counters["admission_rejected"] += 1
                return None
            for key in list(self._entries):
                if self._in_use() + nbytes <= self.ceiling_bytes:
                    break
                entry = self._entries[key]
                if entry.references == 0:
                    self._remove(entry)
                    self._counters["evictions"] += 1
            if self._in_use() + nbytes > self.ceiling_bytes:
                self._counters["admission_rejected"] += 1
                return None
            self._reserved_bytes += nbytes
            self._note_peak()
            return _Reservation(path_key, nbytes, self._invalidations.get(path_key, 0))

    def cancel(self, reservation: _Reservation) -> None:
        with self._lock:
            self._reserved_bytes -= reservation.nbytes

    def publish(
        self, reservation: _Reservation, entry: CacheEntry, *, load_ms: float | None = None
    ) -> CacheEntry:
        """Turn a reservation into an entry referenced by the caller.

        The entry becomes resident only if the path was neither invalidated nor retired since the
        reservation; otherwise it is detached (still counted) and freed when the caller releases
        it. Older entries for the same path are removed, since a newer generation replaced them.
        """
        with self._lock:
            self._reserved_bytes -= reservation.nbytes
            if entry.nbytes > reservation.nbytes:  # pragma: no cover - estimate is exact
                raise AssertionError("cache entry larger than its reservation")
            self._counters["loads"] += 1
            if load_ms is not None:
                self._last_load_ms = load_ms
            entry.references = 1
            index_id = entry.key[1]
            admissible = (
                self._invalidations.get(reservation.path_key, 0) == reservation.invalidations
                and (reservation.path_key, index_id) not in self._retired
            )
            if admissible:
                for key in [k for k in self._entries if k[0] == reservation.path_key]:
                    self._remove(self._entries[key])
                entry.resident = True
                self._entries[entry.key] = entry
                self._resident_bytes += entry.nbytes
            else:
                self._detached_bytes += entry.nbytes
            self._note_peak()
            return entry

    def release(self, entry: CacheEntry) -> None:
        with self._lock:
            entry.references -= 1
            if entry.references == 0 and not entry.resident:
                self._detached_bytes -= entry.nbytes

    # invalidation
    def _remove(self, entry: CacheEntry) -> None:
        del self._entries[entry.key]
        entry.resident = False
        self._resident_bytes -= entry.nbytes
        if entry.references > 0:
            self._detached_bytes += entry.nbytes

    def invalidate_path(self, path_key: str, reason: str) -> None:
        if reason not in _INVALIDATION_REASONS:
            raise ValueError("Unknown invalidation reason.")
        with self._lock:
            self._invalidations[path_key] = self._invalidations.get(path_key, 0) + 1
            self._invalidation_counts[reason] += 1
            for key in [k for k in self._entries if k[0] == path_key]:
                self._remove(self._entries[key])

    def retire(self, path_key: str, index_id: str, *, counted: bool = True) -> None:
        """Mark one file identity retired and drop its entries; nothing can re-admit it.

        ``counted=False`` is for the store's own retirement, whose commit already counted one
        ``retire`` invalidation.
        """
        with self._lock:
            self._retired.add((path_key, index_id))
            self._invalidations[path_key] = self._invalidations.get(path_key, 0) + 1
            if counted:
                self._invalidation_counts["retire"] += 1
            for key in [k for k in self._entries if k[0] == path_key]:
                self._remove(self._entries[key])

    def is_retired(self, path_key: str, index_id: str) -> bool:
        with self._lock:
            return (path_key, index_id) in self._retired


_CACHE_GUARD = threading.Lock()
_CACHE: VectorCache | None = None


def get_vector_cache() -> VectorCache:
    """The process-wide cache, created on first use with the default ceiling."""
    global _CACHE
    with _CACHE_GUARD:
        if _CACHE is None:
            _CACHE = VectorCache()
        return _CACHE


def configure_vector_cache(max_mb: int) -> VectorCache:
    """Set the ceiling at process start (SEC-2 S2 wires ``DOCUMENT_INDEX_CACHE_MAX_MB``).

    A different ceiling after the cache exists is refused: configuration changes take effect only
    at process start, when the cache is empty.
    """
    global _CACHE
    validate_cache_max_mb(max_mb)
    with _CACHE_GUARD:
        if _CACHE is None:
            _CACHE = VectorCache(max_mb)
        elif _CACHE.ceiling_bytes != max_mb * 1024 * 1024:
            raise RuntimeError("The document index cache is already configured.")
        return _CACHE


# --- SQLCipher MemoryError classification (section 8) --------------------------------------------


def classify_sqlcipher_memory_error(
    path: Path, encryption_key: bytes, *, read_only: bool = False
) -> str | None:
    """Probe a keyed file on a fresh connection after SQLCipher raised ``MemoryError``.

    Returns ``index_key_mismatch`` when the configured key cannot read the file (every page fails
    its HMAC, or the file is "not a database"), ``index_unreadable`` when only some pages fail, and
    ``None`` when the file verifies cleanly, in which case the caller treats the original
    ``MemoryError`` as a resource failure, not a key or corruption failure.

    The probe also returns ``None`` when it cannot decide: it ran out of memory itself, met a
    transient condition (busy, locked, I/O, full) or could not stat the file. Those say nothing
    about the key or the file. It opens with ``mode=ro`` for a read-only store and ``mode=rw``
    otherwise, so it never creates a missing file, and a read-only store's probe never runs
    recovery on it.
    """
    mode = "ro" if read_only else "rw"
    connection = None
    try:
        connection = encrypted_sqlite.connect(
            path.resolve().as_uri() + f"?mode={mode}", encryption_key=encryption_key, uri=True
        )
        page_size = int(connection.execute("PRAGMA cipher_page_size").fetchone()[0])
        failures = [str(row[0]) for row in connection.execute("PRAGMA cipher_integrity_check")]
        pages = max(1, path.stat().st_size // max(1, page_size))
    except _DATABASE_ERRORS as exc:
        code = _error_code(exc)
        primary = code & 0xFF if code is not None else None
        if primary == _SQLITE_NOTADB:
            return "index_key_mismatch"
        if primary in _TRANSIENT_CODES:
            return None
        return "index_unreadable"
    except (MemoryError, OSError):
        return None
    finally:
        if connection is not None:
            try:
                connection.close()
            except _DATABASE_ERRORS:
                pass
    if not failures:
        return None
    first_page_failed = any(line.endswith(" page 1") for line in failures)
    return (
        "index_key_mismatch"
        if first_page_failed and len(failures) >= pages
        else ("index_unreadable")
    )


# --- the store ----------


@dataclass(frozen=True)
class _Prepared:
    rows: list[tuple[int, str, str | None, str, str, bytes]]
    dimensions: int


class SqliteDocumentStore:
    """One workspace's document index: exact cosine search over one SQLite or SQLCipher file."""

    def __init__(
        self,
        index_path: Path,
        embedder: TextEmbedder,
        *,
        scope: str,
        embedding_model: str,
        encryption_key: bytes | None = None,
        encryption_required: bool = False,
        read_only: bool = False,
        cache: VectorCache | None = None,
    ) -> None:
        if not isinstance(scope, str) or _SCOPE.fullmatch(scope) is None:
            raise ValueError("The index scope is not a safe identifier.")
        if not isinstance(embedding_model, str) or _MODEL.fullmatch(embedding_model) is None:
            raise ValueError("The embedding model identity is not valid.")
        if encryption_required and encryption_key is None:
            raise _failure("index_key_required")
        if encryption_key is not None and len(encryption_key) != (
            encrypted_sqlite.ENCRYPTION_KEY_BYTES
        ):
            raise ValueError("The document index encryption key has the wrong length.")
        self.embedder = embedder
        self.scope = scope
        self.embedding_model = embedding_model
        self._path = Path(index_path)
        self._key = encryption_key
        self._read_only = read_only
        self._cache = cache if cache is not None else get_vector_cache()
        self._path_key = _path_key(self._path)
        self._lock = _REGISTRY.lock_for(self._path_key)
        self._connection: Any = None
        self._index_id = ""
        self._retired = False
        self._closed = False
        self._lexical_cache: tuple[tuple[str, int], BM25Index, list[tuple[str, dict]]] | None = None
        with self._lock:
            self._open()
        _REGISTRY.opened(self._path_key)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(keyed={self._key is not None}, read_only={self._read_only})"

    @property
    def keyed(self) -> bool:
        return self._key is not None

    # -- opening ---------------------------------------------------------------------------------

    def _connect(self) -> Any:
        if self._read_only:
            target: Path | str = self._path.resolve().as_uri() + "?mode=ro"
        else:
            target = self._path
        connection = encrypted_sqlite.connect(
            target,
            encryption_key=self._key,
            uri=self._read_only,
            check_same_thread=False,
        )
        connection.isolation_level = None
        return connection

    def _configure(self, connection: Any) -> None:
        connection.execute("PRAGMA busy_timeout = 5000")
        if not self._read_only:
            mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise _failure("index_unreadable")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA temp_store = MEMORY")
        if int(connection.execute("PRAGMA temp_store").fetchone()[0]) != 2:
            raise _failure("index_unreadable")
        # Each open verifies the whole file, which would otherwise leave SQLite's default 2 MiB
        # page cache full per connection, outside the vector cache's ceiling (SEC-2 S2 profiling
        # of P12). Ranking reads the vector cache, so a small page cache costs no query time.
        connection.execute(f"PRAGMA cache_size = -{PAGE_CACHE_KIB}")

    def _open(self) -> None:
        try:
            exists = self._path.is_file() and self._path.stat().st_size > 0
            if self._path.exists() and not self._path.is_file():
                raise _failure("index_unreadable")
            if not exists and self._read_only:
                raise _failure("index_unreadable")
            header = b""
            if exists:
                with self._path.open("rb") as handle:
                    header = handle.read(len(_SQLITE_MAGIC))
                if self._key is not None and header == _SQLITE_MAGIC:
                    raise _failure("index_key_mismatch")
            else:
                self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # stat, read or mkdir; the message would carry the path
            raise _failure("index_unreadable", exc) from exc
        connection = None
        try:
            connection = self._connect()
            self._connection = connection
            self._configure(connection)
            if not exists or self._uninitialised(connection):
                self._initialise(connection)
            self._verify(connection)
        except DocumentIndexError:
            self._discard_connection()
            raise
        except MemoryError as exc:
            self._discard_connection()
            category = (
                classify_sqlcipher_memory_error(self._path, self._key, read_only=self._read_only)
                if self._key is not None
                else None
            )
            if category is None:
                raise
            raise _failure(category, exc) from exc
        except _DATABASE_ERRORS as exc:
            self._discard_connection()
            raise _failure(self._classify_open_error(exc, header), exc) from exc

    def _classify_open_error(self, exc: BaseException, header: bytes) -> str:
        code = _error_code(exc)
        primary = code & 0xFF if code is not None else None
        if primary == _SQLITE_NOTADB:
            if self._key is not None:
                return "index_key_mismatch"
            if header and header != _SQLITE_MAGIC:
                return "index_key_mismatch"
        if primary in _TRANSIENT_CODES:
            return "index_resource_exhausted"
        return "index_unreadable"

    def _uninitialised(self, connection: Any) -> bool:
        """True for a file an earlier first open left empty: no schema and ``user_version`` 0.

        ``PRAGMA journal_mode = WAL`` writes page 1 before the schema transaction commits, so a
        crash, kill or busy timeout in between leaves such a file. It holds nothing, so finishing
        the initialisation loses nothing; ``_initialise`` takes the write lock and backs off if
        another process completed it meanwhile. A read-only store cannot initialise and fails.
        """
        if self._read_only:
            return False
        if int(connection.execute("PRAGMA user_version").fetchone()[0]) != 0:
            return False
        return int(connection.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]) == 0

    def _initialise(self, connection: Any) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            exists = connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE name = 'index_meta'"
            ).fetchone()[0]
            if exists:  # another process created it first
                connection.execute("ROLLBACK")
                return
            for statement in _SCHEMA:
                connection.execute(statement)
            now = _now()
            meta = _Meta(
                format_version=FORMAT_VERSION,
                scope=self.scope,
                embedding_model=self.embedding_model,
                dimensions=0,
                dtype=DTYPE,
                byte_order=BYTE_ORDER,
                metric=METRIC,
                normalization=NORMALIZATION,
                chunk_count=0,
                content_digest="",
                generation=0,
                index_id=secrets.token_hex(16),
                state=STATE_ACTIVE,
                created_at=now,
                replaced_at=now,
            )
            meta = replace(meta, content_digest=_digest_start(meta).hexdigest())
            connection.executemany(
                "INSERT INTO index_meta (key, value) VALUES (?, ?)",
                sorted(meta.as_strings().items()),
            )
            connection.execute(f"PRAGMA user_version = {FORMAT_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    def _verify(self, connection: Any) -> None:
        """Section 6 open checks: format, integrity, header, row shape and the content digest."""
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            raise _failure("index_unreadable")
        if version != FORMAT_VERSION:
            raise _failure("index_format_unsupported")
        if self._key is not None:
            failures = connection.execute("PRAGMA cipher_integrity_check").fetchall()
            if failures:
                raise _failure("index_unreadable")
        else:
            result = connection.execute("PRAGMA quick_check").fetchall()
            if result != [("ok",)]:
                raise _failure("index_unreadable")
        connection.execute("BEGIN")
        try:
            meta = self._read_meta(connection)
            self._check_header(meta, opening=True)
            self._index_id = meta.index_id
            self._scan(connection, meta, lambda *_: None)
        finally:
            connection.execute("ROLLBACK")

    # -- header and scanning -----------------------------------------------------------------------

    def _read_meta(self, connection: Any) -> _Meta:
        rows = connection.execute("SELECT key, value FROM index_meta").fetchall()
        raw = {str(key): value for key, value in rows}
        if not all(isinstance(value, str) for value in raw.values()):
            raise _failure("index_unreadable")
        try:
            return _Meta.parse(raw)
        except ValueError as exc:
            raise _failure("index_unreadable", exc) from exc

    def _check_header(self, meta: _Meta, *, opening: bool = False) -> None:
        if meta.format_version != FORMAT_VERSION or (
            meta.dtype,
            meta.byte_order,
            meta.metric,
            meta.normalization,
        ) != (DTYPE, BYTE_ORDER, METRIC, NORMALIZATION):
            raise _failure("index_format_unsupported")
        if meta.scope != self.scope:
            raise _failure("index_scope_mismatch")
        if meta.embedding_model != self.embedding_model or meta.dimensions > MAX_DIMENSIONS:
            raise _failure("index_model_mismatch")
        if meta.chunk_count > 0 and meta.dimensions == 0:
            raise _failure("index_unreadable")
        if not opening and meta.index_id != self._index_id:
            raise _failure("index_unreadable")
        if meta.state == STATE_RETIRED:
            self._mark_retired(meta.index_id)
            raise _failure("index_retired")
        if meta.state != STATE_ACTIVE:
            raise _failure("index_unreadable")

    def _scan(
        self,
        connection: Any,
        meta: _Meta,
        on_block: Callable[
            [int, npt.NDArray[np.float32], Sequence[str | None]],
            None,
        ],
    ) -> None:
        """Read every row in position order, validating it and the content digest.

        ``on_block(start, vectors, filenames)`` receives each validated block. A caller must not
        use what it collected unless the scan returns: the digest is only known at the end.
        """
        width = meta.dimensions * 4
        digest = _digest_start(meta)
        expected = 0
        cursor = connection.execute(_SELECT_ROWS)
        while True:
            rows = cursor.fetchmany(SCAN_BLOCK_ROWS)
            if not rows:
                break
            if expected + len(rows) > meta.chunk_count:  # more rows than the header records
                raise _failure("index_unreadable")
            try:
                block, names = _validate_block(rows, expected, width, meta.dimensions, digest)
                on_block(expected, block, names)
            except MemoryError as exc:
                # NumPy, JSON or caller work, never a SQLCipher statement (section 8).
                raise _failure("index_resource_exhausted", exc) from exc
            expected += len(rows)
        if expected != meta.chunk_count:
            raise _failure("index_unreadable")
        if not secrets.compare_digest(digest.hexdigest(), meta.content_digest):
            raise _failure("index_unreadable")

    # -- guards and transactions -------------------------------------------------------------------

    @contextmanager
    def _guard(self) -> Iterator[None]:
        """Map SQLite/SQLCipher failures to section 6 categories, keeping the original chained."""
        try:
            yield
        except MemoryError as exc:
            category = (
                classify_sqlcipher_memory_error(self._path, self._key, read_only=self._read_only)
                if self._key is not None
                else None
            )
            if category is None:
                raise
            raise _failure(category, exc) from exc
        except _DATABASE_ERRORS as exc:
            code = _error_code(exc)
            primary = code & 0xFF if code is not None else None
            category = (
                "index_resource_exhausted" if primary in _TRANSIENT_CODES else "index_unreadable"
            )
            raise _failure(category, exc) from exc

    def _check_usable(self) -> None:
        # Retirement is checked first: workspace deletion retires and then closes the store an
        # in-flight retrieval may still hold, and that retrieval must fail as ``index_retired``
        # (a deterministic refusal, contract section 6), not as a programming error.
        if self._retired or self._cache.is_retired(self._path_key, self._index_id):
            self._retired = True
            raise _failure("index_retired")
        if self._closed:
            raise RuntimeError("This document index store is closed.")
        if self._connection is None:  # discarded after a failed rollback: reopen to continue
            raise _failure("index_unreadable")

    def _mark_retired(self, index_id: str, *, counted: bool = True) -> None:
        self._retired = True
        self._lexical_cache = None
        if index_id:
            self._cache.retire(self._path_key, index_id, counted=counted)

    @contextmanager
    def _read_transaction(self) -> Iterator[_Meta]:
        connection = self._connection
        with self._guard():
            connection.execute("BEGIN")
            try:
                meta = self._read_meta(connection)
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        try:
            self._check_header(meta)
            yield meta
        finally:
            with self._guard():
                if connection.in_transaction:
                    connection.execute("ROLLBACK")

    def _commit(self) -> None:
        """Commit the open write transaction (a seam for fault-injection tests)."""
        self._connection.execute("COMMIT")

    def _write(self, mutate: Callable[[Any, _Meta], None], reason: str) -> None:
        if self._read_only:
            raise PermissionError("This document index is opened read-only.")
        connection = self._connection
        with self._guard():
            connection.execute("BEGIN IMMEDIATE")
        try:
            with self._guard():
                meta = self._read_meta(connection)
            self._check_header(meta)
            with self._guard():
                mutate(connection, meta)
        except BaseException:
            try:
                with self._guard():
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
            except BaseException:
                self._discard_connection()  # never keep the file's write lock
                raise
            raise
        try:
            with self._guard():
                self._commit()
        except BaseException:
            # The outcome is unknown: drop every entry for the path; the next call re-reads SQLite.
            self._cache.invalidate_path(self._path_key, "commit_unknown")
            self._lexical_cache = None
            try:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            except _DATABASE_ERRORS:
                pass
            if connection.in_transaction:
                self._discard_connection()  # never keep the file's write lock
            raise
        self._cache.invalidate_path(self._path_key, reason)
        self._lexical_cache = None

    @staticmethod
    def _write_rows(
        connection: Any, meta: _Meta, rows: Sequence[tuple[int, str, str | None, str, str, bytes]]
    ) -> None:
        """Replace every row and the header with ``meta``'s values plus a fresh digest."""
        connection.execute("DELETE FROM chunks")
        if rows:
            connection.executemany(_INSERT_ROW, rows)
        digest = _digest_start(meta)
        for start in range(0, len(rows), _WRITE_BLOCK_ROWS):
            block = rows[start : start + _WRITE_BLOCK_ROWS]
            positions, ids, names, texts, metadata, vectors = zip(*block, strict=True)
            _digest_block(
                digest, positions, ids, names, texts, metadata, vectors, meta.dimensions * 4
            )
        final = replace(meta, content_digest=digest.hexdigest())
        connection.executemany(
            "UPDATE index_meta SET value = ? WHERE key = ?",
            [(value, key) for key, value in final.as_strings().items()],
        )

    # -- writes ------------------------------------------------------------------------------------

    def _prepare(self, chunks: list[DocumentChunk], batch_size: int) -> _Prepared:
        """Embed and validate everything before storage is touched (section 5, Replacement)."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1.")
        seen: set[str] = set()
        for chunk in chunks:
            if not isinstance(chunk.id, str) or not chunk.id:
                raise ValueError("Every chunk needs a non-empty string id.")
            if chunk.id in seen:
                raise ValueError("Chunk ids must be unique within one replacement.")
            seen.add(chunk.id)
        if not chunks:
            return _Prepared(rows=[], dimensions=0)
        embedder = self.embedder
        if is_array_native(embedder):
            matrix = _embed_arrays(embedder, chunks, batch_size)
        else:
            matrix = normalize_rows(self._embed_lists(chunks, batch_size))
        dimensions = int(matrix.shape[1])
        rows = []
        # One opaque, fixed-width value per contiguous row. V (unlike S) preserves trailing
        # zero bytes. Convert only a block at a time, without allocating ndarray row views.
        vectors = matrix.view(f"V{dimensions * matrix.itemsize}").reshape(-1)
        for start in range(0, len(chunks), _WRITE_BLOCK_ROWS):
            block = chunks[start : start + _WRITE_BLOCK_ROWS]
            records = [dict(chunk.metadata) for chunk in block]
            encoded = _metadata_block(records)
            blobs = vectors[start : start + len(block)].tolist()
            for position, (chunk, record, metadata, blob) in enumerate(
                zip(block, records, encoded, blobs, strict=True), start
            ):
                filename = record.get("filename")
                if filename is not None and not isinstance(filename, str):
                    raise ValueError("Chunk metadata 'filename' must be a string.")
                if not isinstance(chunk.text, str):
                    raise ValueError("Chunk text must be a string.")
                rows.append((position, chunk.id, filename, chunk.text, metadata, blob))
        return _Prepared(rows=rows, dimensions=dimensions)

    def _embed_lists(self, chunks: list[DocumentChunk], batch_size: int) -> list[list[float]]:
        """The ``TextEmbedder`` path: Python float lists, converted later in one call.

        One call, deliberately. It holds the GIL for the whole conversion (~120 ms at 5,000 x
        384), but slicing it spread the same work across many more concurrent queries and raised
        the other-index p95 by ~5-9 ms in matched P13 rounds (SEC-2 S3 diagnostic, 2026-12-14).
        """
        vectors: list[list[float]] = []
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            embedded = self.embedder.embed_texts([chunk.text for chunk in batch])
            if len(embedded) != len(batch):
                raise ValueError("Embedding count did not match the number of document chunks.")
            vectors.extend(embedded)
        _check_width({len(vector) for vector in vectors})
        return vectors

    def replace_chunks(
        self, chunks: list[DocumentChunk], batch_size: int = DEFAULT_EMBEDDING_BATCH_SIZE
    ) -> None:
        """Atomically replace the whole index. Any failure leaves the previous index served."""
        with self._lock:
            self._check_usable()
        prepared = self._prepare(chunks, batch_size)

        def mutate(connection: Any, meta: _Meta) -> None:
            if prepared.dimensions and meta.dimensions and prepared.dimensions != meta.dimensions:
                raise _failure("index_model_mismatch")
            updated = replace(
                meta,
                dimensions=prepared.dimensions or meta.dimensions,
                chunk_count=len(prepared.rows),
                generation=meta.generation + 1,
                replaced_at=_now(),
            )
            self._write_rows(connection, updated, prepared.rows)

        with self._lock:
            self._check_usable()
            self._write(mutate, "replace")

    def reset(self) -> None:
        """Remove every chunk; the index stays usable and its generation advances."""

        def mutate(connection: Any, meta: _Meta) -> None:
            updated = replace(
                meta, chunk_count=0, generation=meta.generation + 1, replaced_at=_now()
            )
            self._write_rows(connection, updated, [])

        with self._lock:
            self._check_usable()
            self._write(mutate, "reset")

    def retire(self) -> None:
        """Commit ``state = retired`` with no rows, drop cached vectors and close (section 5.1, 9).

        After this returns, no store object in any process answers from this file: in-process
        stores see the retired registry, other processes read the committed state. Removing the
        file is the caller's job (the existing deletion paths, SEC-2 S4).
        """
        with self._lock:
            if self._closed:
                raise RuntimeError("This document index store is closed.")
            if self._retired:
                return

            def mutate(connection: Any, meta: _Meta) -> None:
                updated = replace(
                    meta,
                    chunk_count=0,
                    generation=meta.generation + 1,
                    state=STATE_RETIRED,
                    replaced_at=_now(),
                )
                self._write_rows(connection, updated, [])

            self._write(mutate, "retire")
            self._mark_retired(self._index_id, counted=False)
            self._close_connection()

    # -- reads -------------------------------------------------------------------------------------

    def current_generation(self) -> int:
        with self._lock:
            self._check_usable()
            with self._read_transaction() as meta:
                return meta.generation

    def count(self) -> int:
        with self._lock:
            self._check_usable()
            with self._read_transaction() as meta:
                return meta.chunk_count

    def query(
        self,
        question: str,
        top_k: int = 4,
        max_distance: float | None = None,
        where: dict | None = None,
        *,
        expected_generation: int | None = None,
    ) -> list[RetrievedChunk]:
        with self._lock:
            self._check_usable()
        filename = _parse_where(where)
        if not question.strip() or top_k < 1:
            return []
        embedder = self.embedder
        if is_array_native(embedder):
            embedded: npt.NDArray[Any] | list[list[float]] = embedding_matrix(
                embedder, [question], count_error=_ONE_QUERY_VECTOR
            )
        else:
            embedded = embedder.embed_texts([question])
        query_vector = _query_vector(embedded)
        ranked = self._query_unlocked_scoring(
            query_vector, filename, int(top_k), expected_generation
        )
        if ranked is None:  # the generation moved between scoring and fetching: redo, locked
            ranked = self._query_locked(query_vector, filename, int(top_k), expected_generation)
        positions, distances, rows = ranked
        chunks: list[RetrievedChunk] = []
        for position, distance in zip(positions.tolist(), distances.tolist(), strict=True):
            if max_distance is not None and distance > max_distance:
                continue
            content, metadata = rows[position]
            chunks.append(
                RetrievedChunk(
                    text=content,
                    metadata=metadata,
                    distance=distance,
                    relevance_score=max(0.0, min(1.0, 1.0 - distance)),
                )
            )
        return chunks

    def _snapshot(
        self, meta: _Meta, query_vector: npt.NDArray[np.float32], expected_generation: int | None
    ) -> CacheKey | None:
        """Check one read transaction's header for a query; ``None`` means an empty index."""
        if expected_generation is not None and meta.generation != expected_generation:
            raise IndexGenerationChanged()
        if meta.chunk_count == 0:
            return None
        if query_vector.shape[0] != meta.dimensions:
            raise _failure("index_model_mismatch")
        return (
            self._path_key,
            meta.index_id,
            meta.scope,
            meta.generation,
            meta.embedding_model,
            meta.dimensions,
            meta.format_version,
        )

    def _query_unlocked_scoring(
        self,
        query_vector: npt.NDArray[np.float32],
        filename: str | None,
        top_k: int,
        expected_generation: int | None,
    ) -> _Ranked | None:
        """Pin the cache entry under the file lock, score it outside, fetch rows under it again.

        Scoring a pinned entry reads only immutable NumPy arrays, so concurrent queries on one
        index score in parallel (NumPy releases the GIL) instead of queueing on the file lock
        (SEC-2 S3, P8). The rows are fetched in a new read transaction, which must see the same
        cache key (index identity and generation); otherwise ``None`` tells the caller to redo the
        whole call under the lock, so a result never mixes generations. A missing entry (the
        cache cannot admit the index) streams the file under the lock, as before.
        """
        with self._lock:
            self._check_usable()
            with self._read_transaction() as meta:
                key = self._snapshot(meta, query_vector, expected_generation)
                if key is None:
                    return _EMPTY_RANKED
                entry = self._entry(meta, key)
                if entry is None:
                    positions, distances = self._rank_streaming(meta, query_vector, filename, top_k)
                    return self._with_rows(positions, distances)
        try:
            positions, distances = self._rank_entry(entry, key, query_vector, filename, top_k)
        finally:
            self._cache.release(entry)
        if positions.size == 0:
            return _EMPTY_RANKED
        with self._lock:
            self._check_usable()
            with self._read_transaction() as meta:
                if self._snapshot(meta, query_vector, expected_generation) != key:
                    return None
                return self._with_rows(positions, distances)

    def _query_locked(
        self,
        query_vector: npt.NDArray[np.float32],
        filename: str | None,
        top_k: int,
        expected_generation: int | None,
    ) -> _Ranked:
        """The whole call in one read transaction under the file lock (the S1/S2 behaviour)."""
        with self._lock:
            self._check_usable()
            with self._read_transaction() as meta:
                key = self._snapshot(meta, query_vector, expected_generation)
                if key is None:
                    return _EMPTY_RANKED
                entry = self._entry(meta, key)
                if entry is None:
                    positions, distances = self._rank_streaming(meta, query_vector, filename, top_k)
                else:
                    try:
                        positions, distances = self._rank_entry(
                            entry, key, query_vector, filename, top_k
                        )
                    finally:
                        self._cache.release(entry)
                return self._with_rows(positions, distances)

    def _with_rows(
        self, positions: npt.NDArray[np.int64], distances: npt.NDArray[np.float32]
    ) -> _Ranked:
        if positions.size == 0:
            return _EMPTY_RANKED
        with self._guard():
            return positions, distances, self._fetch_rows(positions)

    def _entry(self, meta: _Meta, key: CacheKey) -> CacheEntry | None:
        """A referenced cache entry for this committed generation, loading it if needed."""
        entry = self._cache.lookup(key)
        if entry is None:
            entry = self._load(meta, key)
        return entry

    def _rank_entry(
        self,
        entry: CacheEntry,
        key: CacheKey,
        query_vector: npt.NDArray[np.float32],
        filename: str | None,
        top_k: int,
    ) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float32]]:
        if entry.key != key or entry.keyed != (self._key is not None):
            raise _failure("index_scope_mismatch")  # pragma: no cover - exact-key lookup
        try:
            distances = score_rows(entry.matrix, query_vector)
            if filename is None:
                candidates = entry.positions
            else:
                code = entry.filenames.get(filename)
                if code is None:
                    return np.empty(0, np.int64), np.empty(0, np.float32)
                mask = entry.codes == code
                candidates = entry.positions[mask]
                distances = distances[mask]
            return _select(candidates, distances, top_k)
        except MemoryError as exc:
            raise _failure("index_resource_exhausted", exc) from exc

    def _load(self, meta: _Meta, key: CacheKey) -> CacheEntry | None:
        """Load one committed generation into the cache, inside the caller's read transaction."""
        with self._guard():
            names_bytes = int(
                self._connection.execute(
                    "SELECT coalesce(sum(length(CAST(filename AS BLOB))), 0) "
                    "FROM (SELECT DISTINCT filename FROM chunks WHERE filename IS NOT NULL)"
                ).fetchone()[0]
            )
        rows = meta.chunk_count
        estimate = rows * (meta.dimensions * 4 + 8 + 4) + names_bytes
        reservation = self._cache.reserve(self._path_key, estimate)
        if reservation is None:
            return None
        started = time.perf_counter()
        try:
            try:
                matrix: npt.NDArray[np.float32] = np.empty((rows, meta.dimensions), dtype="<f4")
                codes: npt.NDArray[np.int32] = np.empty(rows, dtype=np.int32)
                positions: npt.NDArray[np.int64] = np.arange(rows, dtype=np.int64)
            except MemoryError as exc:
                raise _failure("index_resource_exhausted", exc) from exc
            filenames: dict[str, int] = {}

            def fill(
                start: int, block: npt.NDArray[np.float32], names: Sequence[str | None]
            ) -> None:
                matrix[start : start + len(block)] = block
                for offset, name in enumerate(names):
                    codes[start + offset] = (
                        -1 if name is None else filenames.setdefault(name, len(filenames))
                    )

            try:
                with self._guard():
                    self._scan(self._connection, meta, fill)
            except MemoryError as exc:
                # Not classified as key or corruption by the guard's probe: a resource failure.
                raise _failure("index_resource_exhausted", exc) from exc
        except BaseException:
            self._cache.cancel(reservation)
            raise
        nbytes = (
            matrix.nbytes
            + positions.nbytes
            + codes.nbytes
            + sum(len(name.encode("utf-8")) for name in filenames)
        )
        entry = CacheEntry(
            key=key,
            matrix=matrix,
            positions=positions,
            codes=codes,
            filenames=filenames,
            keyed=self._key is not None,
            nbytes=nbytes,
        )
        load_ms = (time.perf_counter() - started) * 1000.0
        return self._cache.publish(reservation, entry, load_ms=load_ms)

    def _rank_streaming(
        self,
        meta: _Meta,
        query_vector: npt.NDArray[np.float32],
        filename: str | None,
        top_k: int,
    ) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float32]]:
        """Uncached path: score fixed-size blocks, keeping only one block plus a distance array."""
        try:
            distances: npt.NDArray[np.float32] = np.empty(meta.chunk_count, dtype=np.float32)
            keep: npt.NDArray[np.bool_] = np.ones(meta.chunk_count, dtype=bool)
        except MemoryError as exc:
            raise _failure("index_resource_exhausted", exc) from exc

        def score(start: int, block: npt.NDArray[np.float32], names: Sequence[str | None]) -> None:
            distances[start : start + len(block)] = score_rows(block, query_vector)
            if filename is not None:
                keep[start : start + len(block)] = [name == filename for name in names]

        try:
            with self._guard():
                self._scan(self._connection, meta, score)
        except MemoryError as exc:
            raise _failure("index_resource_exhausted", exc) from exc
        positions: npt.NDArray[np.int64] = np.flatnonzero(keep).astype(np.int64)
        return _select(positions, distances[keep], top_k)

    def _fetch_rows(self, positions: npt.NDArray[np.int64]) -> dict[int, tuple[str, dict]]:
        wanted = positions.tolist()
        found: dict[int, tuple[str, dict]] = {}
        for start in range(0, len(wanted), _FETCH_BATCH):
            batch = wanted[start : start + _FETCH_BATCH]
            placeholders = ",".join("?" * len(batch))
            for position, content, metadata in self._connection.execute(
                "SELECT position, content, metadata FROM chunks "
                f"WHERE position IN ({placeholders})",
                batch,
            ):
                try:
                    parsed = json.loads(metadata)
                except ValueError as exc:
                    raise _failure("index_unreadable", exc) from exc
                if not isinstance(parsed, dict) or not isinstance(content, str):
                    raise _failure("index_unreadable")
                found[int(position)] = (content, parsed)
        if len(found) != len(wanted):
            raise _failure("index_unreadable")
        return found

    def lexical_search(
        self,
        question: str,
        limit: int,
        *,
        filename: str | None = None,
        page_min: int | None = None,
        page_max: int | None = None,
        expected_generation: int | None = None,
    ) -> list[tuple[RetrievedChunk, float]]:
        """BM25 over the current generation; rebuilt whenever ``index_id`` or generation changes."""
        with self._lock:
            self._check_usable()
            if not question.strip():
                return []
            with self._read_transaction() as meta:
                if expected_generation is not None and meta.generation != expected_generation:
                    raise IndexGenerationChanged()
                if meta.chunk_count == 0:
                    return []
                key = (meta.index_id, meta.generation)
                if self._lexical_cache is None or self._lexical_cache[0] != key:
                    with self._guard():
                        rows = self._connection.execute(
                            "SELECT content, metadata FROM chunks ORDER BY position"
                        ).fetchall()
                    texts = [str(content) for content, _ in rows]
                    try:
                        metadatas = [dict(json.loads(metadata)) for _, metadata in rows]
                    except (TypeError, ValueError) as exc:
                        raise _failure("index_unreadable", exc) from exc
                    self._lexical_cache = (
                        key,
                        BM25Index(texts),
                        list(zip(texts, metadatas, strict=True)),
                    )
                _, index, entries = self._lexical_cache
        allowed = {
            position
            for position, (_, metadata) in enumerate(entries)
            if metadata_matches(metadata, filename, page_min, page_max)
        }
        hits = index.search(question, limit, allowed if len(allowed) != len(entries) else None)
        return [
            (
                RetrievedChunk(
                    text=entries[hit.index][0],
                    metadata=entries[hit.index][1],
                    distance=None,
                    relevance_score=hit.score / (hit.score + 4.0),
                ),
                hit.score,
            )
            for hit in hits
        ]

    # -- lifecycle ---------------------------------------------------------------------------------

    def _discard_connection(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            except _DATABASE_ERRORS:
                pass
            self._connection = None

    def _close_connection(self) -> None:
        self._lexical_cache = None
        self._discard_connection()

    def close(self) -> None:
        """Release the file handle; the last store for a path drops that path's cache entries."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._close_connection()
            if _REGISTRY.closed(self._path_key):
                self._cache.invalidate_path(self._path_key, "close")


# --- helpers ----------


_NONE_TYPE: Final = type(None)


def _validate_block(
    rows: Sequence[tuple[Any, ...]],
    start: int,
    width: int,
    dimensions: int,
    digest: Any,
) -> tuple[npt.NDArray[np.float32], list[str | None]]:
    """Check one block of rows (section 5.1, item 8), feed the digest and decode the vectors.

    Column-wise (SEC-2 S3): the checks are the per-row checks of S1, applied to whole columns with
    C-level ``map``/``zip`` and one NumPy decode, so a cache reload holds the GIL far less.
    """
    count = len(rows)
    positions, chunk_ids, filenames, contents, metadatas, embeddings = zip(*rows, strict=True)
    if (
        not set(map(type, positions)) <= {int}
        or positions != tuple(range(start, start + count))
        or not set(map(type, chunk_ids)) <= {str}
        or not set(map(type, filenames)) <= {str, _NONE_TYPE}
        or not set(map(type, contents)) <= {str}
        or not set(map(type, metadatas)) <= {str}
        or not set(map(type, embeddings)) <= {bytes}
        or set(map(len, embeddings)) != {width}
    ):
        raise _failure("index_unreadable")
    try:
        if not _metadata_matches(metadatas, filenames):
            raise _failure("index_unreadable")
    except ValueError as exc:
        raise _failure("index_unreadable", exc) from exc
    _digest_block(digest, positions, chunk_ids, filenames, contents, metadatas, embeddings, width)
    block: npt.NDArray[np.float32] = np.frombuffer(b"".join(embeddings), dtype="<f4").reshape(
        count, dimensions
    )
    if not np.isfinite(block).all():
        raise _failure("index_unreadable")
    norms = np.sqrt(np.einsum("ij,ij->i", block, block, dtype=np.float64))
    if not np.all((norms == 0.0) | (np.abs(norms - 1.0) <= _NORM_TOLERANCE)):
        raise _failure("index_unreadable")
    return block, list(filenames)


def _parse_where(where: dict | None) -> str | None:
    """Only ``None`` or ``{"filename": str}`` (section 4); anything else fails closed."""
    if where is None:
        return None
    if not isinstance(where, dict) or set(where) != {"filename"}:
        raise ValueError("Unsupported document index filter.")
    filename = where["filename"]
    if not isinstance(filename, str):
        raise ValueError("Unsupported document index filter.")
    return filename


def _embed_arrays(
    embedder: ArrayTextEmbedder, chunks: list[DocumentChunk], batch_size: int
) -> npt.NDArray[np.float32]:
    """The ``ArrayTextEmbedder`` path: no Python float objects between model and index.

    Normalise each validated batch straight into the float32 output, before the next provider
    call, so the full float64 matrix (39 MiB at 5,000 x 1,024) is never held (SEC-2 P9). Every
    row is widened exactly to float64 and divided as ``normalize_rows`` does, so the stored bytes
    are identical. Provider, count and width errors keep their precedence over non-finite values.
    """
    normalized: npt.NDArray[np.float32] | None = None
    widths: set[int] = set()
    finite = True
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        block = embedder.embed_array([chunk.text for chunk in batch])
        validate_embedding_batch(
            block, len(batch), "Embedding count did not match the number of document chunks."
        )
        width = block.shape[1]
        widths.add(width)
        if len(widths) != 1 or not 1 <= width <= MAX_DIMENSIONS:
            # Never allocate a full matrix for an invalid width or broadcast a short row.
            # Preserve the old precedence of later provider/shape errors over width errors.
            del block
            continue
        values = np.ascontiguousarray(block, dtype=np.float64)
        del block
        if not finite or not np.isfinite(values).all():
            finite = False
            continue
        if normalized is None:
            normalized = np.empty((len(chunks), width), dtype="<f4")
        norms = np.sqrt(np.einsum("ij,ij->i", values, values))
        safe = np.where(norms > 0.0, norms, 1.0)
        np.divide(
            values, safe[:, None], dtype=np.float64, out=normalized[start : start + len(batch)]
        )
        del values
    _check_width(widths)
    if not finite:
        raise ValueError("Embeddings must be finite numbers.")
    assert normalized is not None
    return normalized


def _check_width(widths: set[int]) -> None:
    if len(widths) != 1:
        raise ValueError("Embeddings in one replacement must share one dimension.")
    if not 1 <= next(iter(widths)) <= MAX_DIMENSIONS:
        raise ValueError("Embedding dimension is out of range.")


def _query_vector(
    embedded: Sequence[Sequence[float]] | npt.NDArray[Any],
) -> npt.NDArray[np.float32]:
    if len(embedded) != 1:
        raise ValueError(_ONE_QUERY_VECTOR)
    vector: npt.NDArray[np.float64] = np.asarray(embedded[0], dtype=np.float64)
    if vector.ndim != 1 or vector.size == 0:
        raise ValueError("The query vector must be one-dimensional.")
    if not np.isfinite(vector).all():
        raise ValueError("The query vector must be finite.")
    norm = math.sqrt(float(np.dot(vector, vector)))
    if norm > 0.0:
        vector = vector / norm
    return np.ascontiguousarray(vector.astype("<f4"))


def _select(
    positions: npt.NDArray[np.int64], distances: npt.NDArray[np.float32], top_k: int
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float32]]:
    """Full stable sort by (distance, position); ``positions`` must be ascending.

    One NumPy call on purpose. A partition-then-sort variant was faster alone but made several
    GIL-releasing calls per query; in matched P13 rounds it raised the other-index p95 by ~5 ms,
    with no P8 gain (SEC-2 S3 diagnostic, 2026-12-14).
    """
    order = np.argsort(distances, kind="stable")[:top_k]
    return positions[order], distances[order]
