"""THROWAWAY measurement prototype of an exact SQLite+NumPy document store.

Not repository code, not the S1 implementation. It exists only so the S0 benchmark can measure the
candidate under the same call boundaries as ChromaDocumentStore. Semantics mirror Chroma cosine:
distance = 1 - dot(normalize(q), normalize(v)), float32, ties broken by insertion position.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from threading import RLock
from time import perf_counter

import numpy as np

from src.documents.lexical import BM25Index
from src.documents.vector_store import RetrievedChunk, metadata_matches

SCHEMA = """
CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks (
  position INTEGER PRIMARY KEY,
  chunk_id TEXT NOT NULL UNIQUE,
  filename TEXT,
  content TEXT NOT NULL,
  metadata TEXT NOT NULL,
  embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_filename ON chunks(filename);
"""


def _connect(path: Path, key: bytes | None) -> sqlite3.Connection:
    if key is None:
        conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    else:
        from sqlcipher3 import dbapi2 as sqlcipher

        conn = sqlcipher.connect(str(path), isolation_level=None, check_same_thread=False)
        conn.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


class ExactProto:
    def __init__(self, path: Path, embedder, key: bytes | None = None, cache: bool = True) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.embedder = embedder
        self.key = key
        self.cache = cache
        self._lock = RLock()
        self._conn = _connect(path, key)
        self._conn.executescript(SCHEMA)
        self._generation: int | None = None
        self._matrix: np.ndarray | None = None
        self._filenames: np.ndarray | None = None
        self._lexical = None
        self.timings: dict[str, float] = {}

    # writes
    def replace_chunks(self, chunks, batch_size: int = 64) -> None:
        with self._lock:
            vectors = []
            for start in range(0, len(chunks), batch_size):
                batch = chunks[start : start + batch_size]
                vectors.extend(self.embedder.embed_texts([c.text for c in batch]))
            rows = []
            dim = None
            for position, (chunk, vec) in enumerate(zip(chunks, vectors, strict=True)):
                arr = np.asarray(vec, dtype="<f4")
                dim = dim or arr.shape[0]
                rows.append(
                    (
                        position,
                        chunk.id,
                        chunk.metadata.get("filename"),
                        chunk.text,
                        json.dumps(chunk.metadata, sort_keys=True),
                        arr.tobytes(),
                    )
                )
            c = self._conn
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute("DELETE FROM chunks")
                c.executemany("INSERT INTO chunks VALUES (?,?,?,?,?,?)", rows)
                c.execute(
                    "INSERT INTO index_meta VALUES ('generation','1') ON CONFLICT(key) DO UPDATE "
                    "SET value = CAST(value AS INTEGER) + 1"
                )
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
            self._generation = None

    def reset(self) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute("DELETE FROM chunks")
            self._conn.execute("COMMIT")
            self._generation = None

    def count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT count(*) FROM chunks").fetchone()[0])

    # reads
    def _current_generation(self) -> int:
        row = self._conn.execute("SELECT value FROM index_meta WHERE key='generation'").fetchone()
        return int(row[0]) if row else 0

    def load(self) -> None:
        t0 = perf_counter()
        rows = self._conn.execute(
            "SELECT filename, embedding FROM chunks ORDER BY position"
        ).fetchall()
        t1 = perf_counter()
        if rows:
            matrix = np.frombuffer(b"".join(r[1] for r in rows), dtype="<f4").reshape(len(rows), -1)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            matrix = matrix / np.where(norms == 0, 1.0, norms)
        else:
            matrix = np.zeros((0, 1), dtype="<f4")
        filenames = np.array([r[0] for r in rows], dtype=object)
        t2 = perf_counter()
        self.timings["sqlite_read_ms"] = (t1 - t0) * 1000
        self.timings["deserialize_ms"] = (t2 - t1) * 1000
        self._matrix, self._filenames = matrix.astype(np.float32, copy=False), filenames

    def search_vector(self, q: np.ndarray, top_k: int, filename: str | None = None):
        with self._lock:
            gen = self._current_generation()
            if not self.cache or self._generation != gen or self._matrix is None:
                self.load()
                self._generation = gen
            matrix, filenames = self._matrix, self._filenames
            t0 = perf_counter()
            if filename is not None:
                idx = np.flatnonzero(filenames == filename)
            else:
                idx = None
            t1 = perf_counter()
            qn = q.astype(np.float32) / (np.linalg.norm(q) or 1.0)
            sub = matrix if idx is None else matrix[idx]
            if sub.shape[0] == 0:
                return []
            sims = sub @ qn
            k = min(top_k, sims.shape[0])
            part = np.argpartition(-sims, k - 1)[:k]
            positions = part if idx is None else idx[part]
            order = sorted(range(k), key=lambda i: (-float(sims[part[i]]), int(positions[i])))
            t2 = perf_counter()
            self.timings["filter_ms"] = (t1 - t0) * 1000
            self.timings["compute_ms"] = (t2 - t1) * 1000
            return [(int(positions[i]), 1.0 - float(sims[part[i]])) for i in order]

    def fetch(self, hits):
        if not hits:
            return []
        ph = ",".join("?" * len(hits))
        rows = dict(
            (r[0], r[1:])
            for r in self._conn.execute(
                f"SELECT position, content, metadata FROM chunks WHERE position IN ({ph})",
                [p for p, _ in hits],
            )
        )
        out = []
        for position, distance in hits:
            content, meta = rows[position]
            out.append(
                RetrievedChunk(
                    text=content,
                    metadata=json.loads(meta),
                    distance=distance,
                    relevance_score=max(0.0, min(1.0, 1.0 - distance)),
                )
            )
        return out

    def query(self, question: str, top_k: int = 4, max_distance=None, where=None):
        if not question.strip():
            return []
        q = np.asarray(self.embedder.embed_texts([question])[0], dtype=np.float32)
        with self._lock:
            hits = self.search_vector(q, top_k, (where or {}).get("filename"))
            t0 = perf_counter()
            chunks = self.fetch(hits)
            self.timings["fetch_ms"] = (perf_counter() - t0) * 1000
        return [c for c in chunks if max_distance is None or c.distance <= max_distance]

    def lexical_search(self, question, limit, *, filename=None, page_min=None, page_max=None):
        if not question.strip():
            return []
        with self._lock:
            gen = self._current_generation()
            if self._lexical is None or self._lexical[0] != gen:
                rows = self._conn.execute(
                    "SELECT content, metadata FROM chunks ORDER BY position"
                ).fetchall()
                texts = [r[0] for r in rows]
                metas = [json.loads(r[1]) for r in rows]
                self._lexical = (gen, BM25Index(texts), list(zip(texts, metas, strict=True)))
            _, index, entries = self._lexical
        allowed = {
            i
            for i, (_, m) in enumerate(entries)
            if metadata_matches(m, filename, page_min, page_max)
        }
        hits = index.search(question, limit, allowed if len(allowed) != len(entries) else None)
        return [
            (
                RetrievedChunk(
                    text=entries[h.index][0],
                    metadata=entries[h.index][1],
                    distance=None,
                    relevance_score=h.score / (h.score + 4.0),
                ),
                h.score,
            )
            for h in hits
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
