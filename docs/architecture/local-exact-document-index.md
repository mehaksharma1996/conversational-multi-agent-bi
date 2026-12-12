# Local exact document index: S0 implementation contract

Status: **Proposed** with [ADR 0027](../adr/0027-local-exact-document-index.md), for owner approval
before any implementation ([#250](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/250)).
Nothing here is implemented. The measurements in section 9 come from a throwaway prototype outside
the repository and are evidence for this decision only.

Words used here: **index** means one workspace's document index (one SQLite file). **Legacy index**
means a Chroma directory or a collection whose recorded backend is `chroma`. **Keyed** means
`APP_ENCRYPTION_KEY` is configured.

## 1. Current interface and responsibilities

The `DocumentIndex` port (`packages/connectors/ports.py`) declares `replace_chunks`, `query`,
`reset` and `close`. Callers also rely on more than the port declares:

| Method | Used by | Contract the new backend must keep |
|---|---|---|
| `replace_chunks(chunks, batch_size=64)` | `packages/retrieval/service.py`, Streamlit upload panel, evaluation environment, benchmarks | Embed every chunk **before** touching storage; then replace the whole index atomically. Any failure leaves the previous index intact and readable. |
| `query(question, top_k=4, max_distance=None, where=None)` | `DocumentRetriever` | Empty or blank question returns `[]`. Empty index returns `[]`. Returns at most `min(top_k, matching count)` chunks, best first, each with `text`, `metadata`, `distance` and `relevance_score = clamp(1 − distance, 0, 1)`. Chunks with `distance > max_distance` are dropped. `where` is `{"filename": str}` or `None`. |
| `lexical_search(question, limit, *, filename, page_min, page_max)` | `DocumentRetriever` hybrid stage | BM25 over the **current** contents, never a stale copy; filter by `metadata_matches`; relevance `score / (score + 4)`. |
| `count()` | rehydration (`open_existing`), the retriever's page-range path, tests | Current number of chunks. |
| `reset()` | `DocumentRetriever.clear` (UI-5 collection delete) | Remove every chunk; the index stays usable. |
| `purge()` (optional) | `DocumentRetriever.purge` | Remove the stored rows when they live outside the workspace directory. |
| `close()` | workspace deletion and expiry, Windows file release | Release every handle so the directory can be deleted. |
| `add_chunks` | **no production caller** (one test) | Not carried forward unless S1 finds a caller. |

Shared helpers `RetrievedChunk`, `metadata_matches` and `page_span` live in
`src/documents/vector_store.py` today; S1 moves them to a backend-neutral module so S5 can delete
the Chroma module.

Construction sites that name `ChromaDocumentStore` directly (all move to the selector in S2):
`packages/retrieval/service.py`, `apps/mcp/server.py`, `packages/evaluation/environment.py`,
`scripts/mcp_tool_eval.py`, `scripts/run_benchmarks.py`, `src/ui/upload_panel.py`. Type hints in
`src/documents/retriever.py` and `packages/connectors/ports.py` also name it.

## 2. Storage format (format version 1)

One file per index. Default locations (S2): `<workspace>/docindex/index.sqlite3` in the API,
`<session>/docindex/index.sqlite3` in Streamlit. The directory name differs from `vectorstore/` on
purpose, so the new code can never open, overwrite or delete a Chroma directory by accident.

```sql
-- PRAGMA user_version = 1 (a fast format check before any table is read)
CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
CREATE TABLE chunks (
  position     INTEGER PRIMARY KEY,           -- 0..n-1 in the order chunks were given
  chunk_id     TEXT    NOT NULL UNIQUE,       -- DocumentChunk.id, unique within the index
  filename     TEXT,                          -- copy of metadata["filename"] for the filter
  content      TEXT    NOT NULL,
  metadata     TEXT    NOT NULL,              -- canonical JSON (sorted keys, no NaN)
  embedding    BLOB    NOT NULL               -- exactly 4 × dimensions bytes
) STRICT;
CREATE INDEX chunks_filename ON chunks(filename);
```

`index_meta` keys, all required:

| Key | Value |
|---|---|
| `format_version` | `1` |
| `scope` | `<tenant>/<workspace>` (API), `streamlit/<session>`, or `mcp` for an operator file; checked on every open |
| `embedding_model` | the model identity the index was built with (`EMBEDDING_MODEL` value, or the evaluation embedder's name) |
| `dimensions` | integer, equal for every row |
| `dtype` | `float32` |
| `byte_order` | `little` |
| `metric` | `cosine` |
| `normalization` | `l2` (vectors are stored unit-length; see section 3) |
| `chunk_count` | number of rows at the last commit |
| `content_digest` | SHA-256 over `chunk_id`, SHA-256(`content`) and SHA-256(`embedding`) in position order |
| `generation` | integer, incremented by every committed replacement or reset |
| `created_at`, `replaced_at` | UTC ISO-8601 |

Stable identity: `chunk_id` comes from the chunker (`<document sha256>-…`), which is derived from the
PDF bytes, so re-uploading the same PDF gives the same ids. `position` is the tie-break and the row
order. A duplicate `chunk_id` in one replacement fails the whole replacement.

Serialization: each embedding is `numpy.asarray(vector, dtype="<f4")`, L2-normalised (section 3),
stored with `.tobytes()`. Reading uses `numpy.frombuffer(..., dtype="<f4")`, so the format is the
same on every supported platform regardless of native byte order. No pickle, no JSON for vectors.

## 3. Similarity, normalisation and ranking

- **Metric.** `distance = 1 − dot(q̂, v̂)` in float32, where `x̂ = x / ‖x‖`. This is what Chroma's
  `hnsw:space = cosine` reports, so `RETRIEVAL_MAX_DISTANCE = 0.7` keeps its meaning.
- **Normalisation.** Stored vectors are normalised once at write (computed in float64, stored as
  float32). The query vector is normalised at query time. A zero vector is stored as zeros and
  scores `distance = 1.0` against everything, as Chroma does. A vector with NaN or infinity fails
  the replacement (Chroma's behaviour there is undefined; ours is explicit).
- **Dimension.** Every vector in one replacement, and every query vector, must have the index's
  `dimensions`; otherwise the call fails closed.
- **Ranking.** Sort by `(distance ascending, position ascending)`. The result must equal a full
  stable sort of all candidates by that key; a partial selection (for example `argpartition`) may be
  used only if it includes every candidate tied with the k-th distance before the final sort.
- **Determinism.** Same index, same query vector, same platform build: identical ids, order and
  distances on every call. Across platforms (Windows and Linux, different BLAS paths) distances may
  differ by float32 rounding; the tolerance is in section 7.
- **Result size.** `min(top_k, number of rows passing the filter)`; `top_k < 1` returns `[]`.

## 4. Filtering, hybrid retrieval and reranking

- `where` accepts only `None` or `{"filename": <str>}`. Any other key or shape raises `ValueError`
  (fail closed); no caller sends anything else today (`RetrievalFilter.chroma_where`, renamed in S2).
- The filename filter is applied **before** ranking: the result is the exact top-k among matching
  rows. Chroma's HNSW filter is also a pre-filter, so results for small filtered sets are equal.
- Page ranges stay a post-filter in `DocumentRetriever` over `count()` candidates, unchanged.
- `lexical_search` rebuilds its BM25 index when `generation` changes (stronger than Chroma's
  "collection id and count" key, which cannot detect a same-size replacement).
- `DocumentRetriever` (dense stage, 0.75/0.25 re-score, RRF fusion, deduplication, reranker) is not
  changed by S1–S5.

## 5. Transactions, concurrency and isolation

**Replacement.** `replace_chunks` embeds and validates every vector first. Then, under the store
lock: `BEGIN IMMEDIATE`; delete all rows; insert all rows; update `index_meta`; `COMMIT`. Any
exception rolls back. Readers see the old or the new index, never a mix.

**Connections.** `journal_mode = WAL`, `synchronous = FULL`, `busy_timeout = 5000` ms,
`foreign_keys = ON`, `temp_store` left at the build default (memory for the locked SQLCipher build;
asserted in S1). One connection per store instance, used under the store's lock.

**In-process concurrency (supported).** A process-wide registry gives one `RLock` per resolved index
path, as Chroma's `_store_lock` does today, so two store objects on the same file take turns. Each
query reads `generation` first and reloads the cached matrix when it changed, so a second store
object sees a replacement immediately (contract test `test_another_live_reader_sees_the_replacement`).

**Several processes on one host (correct, not tuned).** SQLite file locking keeps commits atomic,
WAL gives readers a consistent snapshot, and the per-query `generation` check stops a process from
serving a stale matrix. Each process holds its own matrix copy, so memory scales with processes ×
open indexes. MCP opens read-only (`mode=ro` URI): it needs read access to the `-wal` and `-shm`
files, and it cannot run crash recovery, so it fails closed while a hot journal exists.

**Not supported.** Several hosts sharing one index file, network file systems, or more than one
writer process per index. Multi-host deployment uses pgvector (ADR 0018). Nothing in S1–S5 adds a
server, queue or distributed lock.

**Isolation.** The file path is derived server-side from validated tenant and workspace ids (existing
`_TENANT_DIR`/`_WORKSPACE_DIR` checks). `index_meta.scope` must equal the expected scope on every
open, so a mis-wired path fails closed instead of answering from another workspace. Callers never
supply a path.

**Memory.** An open index caches `rows × dimensions × 4` bytes plus filenames (7.7 MB at 5,000 × 384).
The cache is released on `close()` and on workspace deletion or expiry. There is no process-wide
cache; S1 records the per-index figure and S3 the many-workspace figure.

## 6. Lifecycle, recovery, versioning and corruption

| Event | Behaviour |
|---|---|
| Upload (whole-index replacement) | Section 5. The collection row in `metadata.db` is written only after the commit succeeds (current order in `feature_routes.py`). |
| Crash during replacement | SQLite rolls the transaction back on the next read-write open. The old index is intact. If the crash fell between the index commit and the metadata row, the next upload or workspace removal replaces or deletes the orphan file. |
| Restart (rehydration, ADR 0022) | Open with the recorded backend; check `user_version`, `index_meta` (format, scope, model, dimensions, dtype, byte order, metric), `chunk_count == count(*) == recorded chunk_count`, every BLOB length, and `content_digest`. Any mismatch fails closed as `index_unreadable` (section 8). |
| Collection delete (UI-5) | `reset()` empties the index; S4 also deletes the file when the collection is removed. |
| Workspace delete or expiry | `close()` then the existing directory removal. No extra step. |
| Unknown or newer `format_version` | Fail closed. Format changes are handled by re-indexing; there is no in-place migration in this ADR. |
| Corruption | Plaintext: `PRAGMA quick_check`; keyed: `PRAGMA cipher_integrity_check` (section 8 explains why). Either reporting a problem, a decode error, or any exception while opening or verifying fails closed. The file is kept for inspection; it is removed only by the normal delete and expiry paths. |
| Retention | Unchanged: `SESSION_RETENTION_HOURS` (default 24, any positive value, sliding on use). Expired workspaces are removed lazily, at startup and on workspace create and list. |

Failure categories are names only (`index_unreadable`, `index_scope_mismatch`, `index_model_mismatch`,
`index_format_unsupported`, `index_key_mismatch`, `legacy_index_requires_reupload`). No path, key,
content or SQL appears in logs, telemetry or audit (ADR 0007 allowlists).

## 7. Retrieval parity and quality criteria (gates for S3)

Reference: an exact float64 brute-force calculation over the same normalised vectors
(`numpy.float64`, full sort by `(distance, position)`), independent of the store's code path.

| ID | Criterion | Threshold |
|---|---|---|
| R1 | Store vs float64 reference, every query in the parity suite | Identical ordered `chunk_id`s wherever adjacent reference distances differ by more than 1e-6; `|distance − reference| ≤ 1e-6` for every returned chunk |
| R2 | Ties | Equal distances ordered by `position`; a seeded duplicate-vector test proves it |
| R3 | Repeatability | 100 repeats of the same query on one platform: byte-identical results |
| R4 | Cross-platform | Windows and Linux CI: same ordered ids under R1's rule; distances within 1e-6 |
| R5 | Filename filter | Equals the reference computed on the filtered subset, including the empty result |
| R6 | Distance threshold | Same accept/reject set as the reference at `0.7` and at the contract test's `0.01` and `2.0` |
| R7 | `evals/v1` retrieval cases | Every committed retrieval case passes; `recall_at_k`, `mrr`, `rerank_recall_at_k`, `rerank_mrr` meet `retrieval_metrics_min` **and** are not lower than the S0 Chroma values in section 9 |
| R8 | Precision | `precision@k` is reported for both backends; any drop is explained case by case. Not a gate unless the owner makes it one |
| R9 | Hybrid and reranker | `dense_control` expectations unchanged; the hybrid and reranked runs pass the existing contract and evaluation cases |
| R10 | Shared contract | `tests/test_document_index_contract.py` passes **unchanged** with the new backend added to its parameters (Chroma stays until S5) |

Negative controls (each must fail when its defect is injected; S3 commits them as tests):

- a perturbed ranking (two results swapped) fails R1;
- a wrong tie-break (descending position) fails R2;
- a filter applied after top-k fails R5 on a seeded case where it matters;
- an un-normalised stored vector fails R1;
- a dropped `generation` check fails the live-reader contract test;
- a cross-scope open (scope A's file opened as scope B) fails closed;
- a recorded chunk count of n+1 fails rehydration.

Baselines: `evals/v1` and its baseline change only if a case's observable output changes for a
documented reason (for example an exact result where HNSW was approximate), with the per-case diff,
the reason and owner approval (`docs/governance/evaluation.md`). A metric below its threshold is a
defect to fix, never a reason to re-baseline.

## 8. Encryption (ADR 0021) and keys

- **Rule.** Keyed: open through `src/storage/encrypted_sqlite.connect(path, encryption_key=key)`
  (SQLCipher 4, raw 32-byte key, set before any statement). Not keyed: stdlib `sqlite3`. This is
  the existing rule for `app.db` and `content.db`; no new mechanism, key, KDF or secret store.
- **No plaintext fallback.** Each failure below is `index_key_mismatch` and never leads to creating,
  overwriting or deleting the file:
  - keyed open of a plaintext index; unkeyed open of an encrypted index; wrong key;
  - a replacement whose existing file cannot be opened with the current key configuration (the user
    deletes the collection first, which removes the file without reading it).
- **Exception mapping.** SQLCipher 4.12 raises `DatabaseError("file is not a database")` for a wrong
  or missing key, but `MemoryError` for a write with a wrong key and for `PRAGMA integrity_check` on
  a corrupted keyed file (measured, section 9.5). Open and verify therefore map **every** exception
  to the fail-closed category and never let a later call recreate the file.
- **Plaintext exposure (measured).** With a key, the main file, `-wal`, `-shm` and rollback `-journal`
  contained neither the text canary nor the vector bytes, while open and after close. A backup from
  a keyed database to an unkeyed one is refused by SQLCipher. The locked build has
  `TEMP_STORE=2` (temporary tables in memory unless a pragma overrides it); S1 asserts
  `temp_store` is not `FILE`.
- **Metadata and vectors** are in the same encrypted file; no sidecar or index file exists.
- **Synthetic and local use.** Offline evaluations, benchmarks and unkeyed local development stay
  unencrypted, as existing policy allows for every C2 store.
- **Open question (owner).** Policy today encrypts C2 stores only when a key is configured. Requiring
  a key for any non-local deployment is a DEP-1 decision, not part of this ADR.
- **ADR 0021 disposition.** The waiver stays in force until S4 has shipped and its encryption tests
  pass; then ADR 0021 is marked Superseded by ADR 0027 and the documents in its revisit list are
  updated. If S4 cannot land before 2027-01-31, the owner decides on an extension; this contract
  does not extend it.

## 9. Measured evidence (S0, 2026-12-11)

### 9.1 Setup

- **Machine:** Windows 11 (10.0.26300), AMD64 Family 25 Model 80, 12 logical CPUs.
- **Software:** CPython 3.14.3, NumPy 2.5.3, SQLite 3.50.4, SQLCipher 4.12.0 community
  (`sqlcipher3` 0.6.2), chromadb 1.5.9. Seed 20261211.
- **Code under test:** `ChromaDocumentStore` from `main` at `3a44269`, against a throwaway exact
  prototype (not committed) using the same `RetrievedChunk`, BM25 and `DocumentRetriever` code.
- **Workloads:**
  - Synthetic 110–140-word chunks over 5 files.
  - 1,024-d with the evaluation `HashingEmbedder`, at 169, 1,693 and 5,000 chunks.
  - 384-d (production dimension) with seeded random unit vectors, at 5,000 chunks, the
    `MAX_DOCUMENT_CHUNKS` maximum.
- **Statistics:** p50 / p95 in milliseconds. Warm runs use 300 samples after 20 warm-up calls. The
  retriever uses 150 samples (100 with a page filter). Uncached reads use 60 samples.
  Replacements use 5–10. Reset and expiry use 3. Cold starts use 10 fresh processes. Memory is the
  median of 3 fresh processes.

### 9.2 Results at the maximum workload: 5,000 chunks × 384 dimensions

| Boundary | Chroma | Exact | Exact + SQLCipher |
|---|---:|---:|---:|
| Vector kernel only (matmul + top-12 select) | n/a | 0.43 / 0.56 | 0.44 / 0.59 |
| Vector search with a precomputed query, top-12, text and metadata returned | 3.78 / 4.64 | 0.76 / 0.96 | 0.75 / 0.87 |
| `store.query` (top-12) | 6.69 / 7.70 | 0.77 / 1.07 | 0.78 / 0.97 |
| `store.query` with filename filter | 27.3 / 30.6 | 1.23 / 1.83 | 1.20 / 1.66 |
| `DocumentRetriever` dense, top-4, max distance 0.7 | 7.86 / 10.8 | 0.98 / 1.22 | 0.97 / 1.43 |
| `DocumentRetriever` hybrid (dense + BM25 + RRF) | 30.1 / 36.9 | 20.8 / 23.8 | 20.5 / 29.0 |
| Hybrid with filename and page-range filter | 101 / 119 | 27.7 / 30.8 | 18.4 / 30.3 |
| Uncached query: SQLite read + decode of every vector each call | n/a | 61.4 / 68.2 | 177 / 217 |
| — SQLite read of the 5,000 BLOBs | n/a | 43.3 / 52.6 | 154 / 182 |
| — decode and normalise | n/a | 13.2 / 14.8 | 12.8 / 14.9 |
| — filename mask | n/a | < 0.01 | < 0.01 |
| — fetch 12 result rows | n/a | 0.58 / 0.87 | 0.81 / 1.08 |
| Cold process: open | 2,354 / 2,794 | 3.9 / 5.7 | 18.6 / 33.1 |
| Cold process: first query (loads the index) | 225 / 286 | 66.5 / 72.6 | 180 / 195 |
| Whole-index replacement, populated, embeddings precomputed | 21,746 / 23,421 | 591 / 597 | 1,098 / 1,257 |
| `reset()` of a populated index | 1,629 / 1,633 | 42.0 / 48.6 | 528 / 556 |
| Expiry: directory removal after `close()` | 12.7 / 14.6 | 4.2 / 4.6 | 4.4 / 4.6 |
| 8 threads × 40 `query` calls: per-call latency; throughput | 59.9 / 64.6; 133 q/s | 7.2 / 8.2; 1,081 q/s | 7.3 / 7.9; 1,080 q/s |
| Peak working-set increase (build + 200 queries) | 82.8 MB | 27.2 MB | 36.2 MB |
| On-disk size | 220 MB | 20.8 MB | 20.8 MB |

At 5,000 × 1,024 (evaluation dimension, hashing embedder in the query path), the same pattern holds:

| Boundary | Chroma | Exact | Exact + SQLCipher |
|---|---:|---:|---:|
| `store.query` | 8.04 / 9.32 | 1.53 / 1.97 | 1.75 / 2.47 |
| Dense retrieval | 11.3 / 14.7 | 4.16 / 5.63 | 4.17 / 5.08 |
| Hybrid retrieval | 37.1 / 43.4 | 23.5 / 26.4 | 24.1 / 29.9 |
| Cold open + first query | 2,303 + 321 | 4.3 + 112 | 18.7 + 274 |
| Replacement | 23,144 / 25,585 | 888 / 938 | 1,612 / 1,739 |
| Peak working-set increase | 104.7 MB | 65.9 MB | 74.1 MB |

At 169 and 1,693 chunks (1,024-d), Chroma dense retrieval measured 9.05 and 10.6 ms p50. That
matches the 8.5 and 9.7 ms in `docs/operations/benchmarks.md`, so the Chroma side of the earlier
"about 10 ms" figure is reproduced.

### 9.3 What the "0.4 ms versus about 10 ms" claim does and does not show

- **Reproduced.**
  - The exact kernel takes 0.43 ms p50 at 5,000 × 384.
  - Chroma's dense retrieval takes about 9–11 ms.
- **Not comparable.** The two numbers measure different boundaries.
  - The 0.4 ms is a NumPy kernel with the matrix already in memory.
  - The 10 ms is a whole `DocumentRetriever` call, including the question embedding and Chroma's
    client overhead.
- **Speed-ups at matched boundaries** (production maximum, p50):

  | Boundary | Speed-up |
  |---|---:|
  | Vector search | 5.0× |
  | `store.query` | 8.7× |
  | Dense retrieval | 8.0× |
  | Hybrid retrieval, the production default | **1.45×** |

- **Why hybrid gains least.** It is dominated by the unchanged in-process BM25 stage.
- **Conclusion.** "25 times faster" is **not supported** and must not be used.
- **What is supported.** At the 5,000-chunk limit the exact backend is:
  - faster at every measured boundary;
  - about 37× faster to rebuild;
  - about 10× smaller on disk;
  - lower in peak memory.
- **Real embedding cost is outside this table.** With the real SentenceTransformer, embedding the
  question costs more than any of these figures, so the user-visible gain is smaller still.

### 9.4 Retrieval parity observed

- **`evals/v1` retrieval cases, both backends: identical results.**
  - All 6 cases pass.
  - recall@k 1.0, precision@k 0.6, MRR 0.8, rerank recall@k 1.0, rerank MRR 0.9, dense-control
    recall 0.6.
- **Ranked lists.** 16 of 18 are identical.
  - The 2 that differ (`retrieval-rare-word-missed-by-dense`, dense and hybrid) swap one chunk.
  - The two chunks have the same distance to 6 decimals (0.687228). This is a float32 near-tie,
    which is why section 7 uses a 1e-6 rule rather than exact rank equality with Chroma.
- **Synthetic probes, Chroma's top-12 compared with exact search** (66 probes per configuration):

  | Configuration | Overlap@4 | Identical top-12 order |
  |---|---|---|
  | 1,024-d hashing, 169 chunks | 1.00 | 66/66 |
  | 1,024-d hashing, 1,693 chunks | 1.00 | 64/66 |
  | 1,024-d hashing, 5,000 chunks | 1.00 | 57/66 |
  | 384-d random, 5,000 chunks | 0.94 mean, 0.25 worst | 23/66 |

- **Distance agreement.** Where both backends returned the same chunk, distances agreed within
  6e-7.
- **Interpretation.**
  - Chroma's HNSW is approximate. On unstructured 384-d vectors it misses true neighbours.
  - Exact search returns the true neighbours, so some rankings will change. That is a correctness
    gain, not a regression.
  - The parity reference is therefore a float64 calculation, not Chroma.
  - Real MiniLM embeddings are clustered, and HNSW recall on them is normally higher than on random
    vectors. That is **not measured** here.

### 9.5 SQLCipher behaviour observed

All tests used a synthetic text canary and distinctive float32 bytes.

- **No plaintext on disk.**
  - In WAL mode the canary and the vector bytes did not appear in the main file, `-wal` or `-shm`,
    either before checkpoint or after close.
  - In rollback-journal mode they did not appear in the `-journal` during an open write.
- **Temporary storage.** The build has `TEMP_STORE=2` (memory), and `PRAGMA temp_store` reads `0`
  (default).
- **Backups.** A backup-API copy from a keyed database into an unkeyed one failed with
  `OperationalError`. Into a keyed one it succeeded and stayed encrypted.
- **Opening and restart.**
  - A wrong key, a missing key, stdlib `sqlite3` on a keyed file, and a keyed open of a plaintext
    file each raised `DatabaseError: file is not a database`.
  - A write attempted with a wrong key raised `MemoryError`. The database was intact afterwards.
  - Reopening with the right key returned all rows.
- **Corruption.**
  - A flipped data page made a full scan fail with "database disk image is malformed".
  - On the same file, `PRAGMA integrity_check` raised `MemoryError`, while
    `PRAGMA cipher_integrity_check` reported "HMAC verification failed for page 4".
  - A truncated file failed to open.
- **Logging.** SQLCipher writes core error lines (page numbers only, no content) to stderr on these
  failures. S1 checks that they carry no data, and sets `cipher_log_level` if they do.

### 9.6 Limitations

- **Hardware and platform.**
  - One laptop on Windows and Python 3.14. The images run Linux and Python 3.12, which was not
    measured.
  - "Cold" means a cold process with a warm OS file cache, not a cold disk.
- **The prototype differs from the S1 design.**
  - It normalises at load rather than at write.
  - It runs `synchronous=NORMAL`.
  - It does no integrity or digest check at open.
  - S1 re-measures all of these.
- **Workload.**
  - Synthetic text and vectors; no real MiniLM embeddings.
  - Hybrid timings depend on chunk text length.
- **Concurrency.** Threads inside one process share the store lock, so the figures show queueing,
  not parallel speed-up. Several processes were not measured.
- **Measurement disturbance.** A focused pytest run (about 3 minutes) overlapped the 169- and
  1,693-chunk configurations. The 5,000-chunk results ran with only short (under 5 s) unrelated
  commands alongside.
- **Indicative only.** These are not a CI gate. `docs/operations/benchmarks.md` rules apply.

## 10. Performance acceptance thresholds (fixed before implementation)

These thresholds are fixed now, before S1 exists, and are judged in S1 and again in S3.

- **Workload.** The section 9 workloads, rebuilt as a committed benchmark case in S3.
- **Machine.** The same reference machine, or a re-measured Chroma baseline on whatever machine
  is used.
- **Scope.** The production maximum (5,000 × 384) and the evaluation maximum (5,000 × 1,024),
  each keyed and unkeyed.
- **Chroma baselines.** "Chroma S0" means the section 9 Chroma value.

| ID | Measure | Threshold | S0 prototype (5,000 × 384, unkeyed / keyed) |
|---|---|---|---|
| P1 | Warm `query`, top-12, p95 | ≤ 3 ms at 384-d; ≤ 5 ms at 1,024-d | 1.07 / 0.97 |
| P2 | Filtered `query`, p95 | ≤ 5 ms | 1.83 / 1.66 |
| P3 | Dense retrieval, p95 | ≤ 5 ms, and not above Chroma S0 at the same size | 1.22 / 1.43 |
| P4 | Hybrid retrieval, p95 | Not above Chroma S0 at the same size (36.9 ms at 384-d, 43.4 ms at 1,024-d) | 23.8 / 29.0 |
| P5 | Cold open, verify and first query, p95 | ≤ 500 ms unkeyed and ≤ 1,000 ms keyed at either dimension, **including** the section 6 integrity and digest checks | 78 / 228 (no integrity check yet) |
| P6 | Whole-index replacement (embedding excluded), p95 | ≤ 3 s keyed at 5,000 × 1,024 | 0.60 / 1.26 s |
| P7 | `reset()` p95 | ≤ 2 s; expiry directory removal ≤ 1 s | 0.05 / 0.56 s; 5 ms |
| P8 | 8 threads × 40 queries | No errors; per-call p95 ≤ 25 ms; throughput ≥ 2 × Chroma S0 | 8.2 / 7.9 ms; 1,081 / 1,080 q/s against 133 |
| P9 | Peak working-set increase, one open index | ≤ Chroma S0 at the same size (82.8 MB at 384-d, 104.7 MB at 1,024-d) | 27.2 / 36.2 MB |
| P10 | End-to-end interactive budget | No request class exceeds the 2 s compute budget in `docs/operations/request-budgets.md` because of the index | holds |

- **Cache.** P1 to P4 assume the in-memory matrix cache of section 5. Without it, every query
  pays the uncached read (61 / 177 ms), which fails P1 to P3. The cache is therefore a
  requirement, not an optimisation.
- **FAISS fallback trigger.** If P1 to P4 or P8 fail at the supported maximum after the design's own
  measures (cache, write-time normalisation), S1 or S3 stops. The FAISS in-memory fallback then goes
  to the owner with the failing figures.
- **What does not trigger it.** A failure caused by the integrity check (P5) or by SQLCipher I/O is
  addressed in the store, not by switching to FAISS.
- **Growth beyond the limit.** No threshold assumes `MAX_DOCUMENT_CHUNKS` above 5,000. The exact
  kernel measured 4.4 ms at 50,000 × 384 in the earlier study, which is indicative only. Raising
  the limit is a separate decision with its own measurement.

## 11. Existing Chroma workspaces (cutover)

**Decision (owner-approved in principle): fail closed, explicit re-upload, no export tool.** The
facts below were checked against the code on 2026-12-11 and should be confirmed before S4.

**Retention, as implemented.**

- `SESSION_RETENTION_HOURS` defaults to 24 and accepts **any positive integer**; there is no upper
  bound.
- Expiry is **sliding**: every workspace lookup extends it. An active workspace can therefore live
  indefinitely.
- Expired workspaces are removed **lazily**: at API startup, and when a workspace is created or
  listed. There is no timer. A deployment can thus hold a Chroma directory past its nominal expiry
  until one of those events.
- Consequence: the earlier claim that legacy indexes disappear "within one retention window" holds
  only for the default configuration with inactive workspaces. The cutover must not rely on it.

**Persistent state affected.**

| State | Where | Affected? |
|---|---|---|
| Chroma index (chunk text, metadata, embeddings) | `<workspace>/vectorstore/` | **Unreadable after S5** |
| Document collection rows (`index_backend = 'chroma'`, filenames, hashes, counts) | `metadata.db` | Kept, marked legacy |
| Tables, analyses, reports, conversations, messages, exports | `app.db`, `content.db`, `metadata.db`, uploads | **Not affected** |
| Streamlit session index | `<session>/vectorstore/` | Unreadable; sessions do not survive a restart today |
| MCP document search | operator-chosen `MCP_VECTORSTORE_DIR` | Unreadable; the operator rebuilds |
| Evaluation, benchmark and test indexes | temporary directories | None persist |

**Data that cannot be recreated from the server.** Uploaded PDFs are not kept after indexing; the
payload lives only in memory during the request. The index is therefore the only server-side copy of
the PDF-derived chunks. They can be recreated only by re-uploading the PDFs. For a user who no
longer has the files, the documents become unsearchable. Answers already given stay in the
conversation history (`content.db`), which is untouched. The same holds for an MCP operator whose
source PDFs are gone. This is the accepted cost of the decision and must be stated in release notes.

**Detection (S4).** A collection is legacy when **either**:

- its recorded `index_backend` is `chroma`; or
- the workspace has a `vectorstore/` directory containing `chroma.sqlite3` and no `docindex/` index.

Detection reads names and file existence only. It never imports chromadb or reads the files.

**Behaviour (S4).**

- **API rehydration.** A legacy collection row is **kept**, marked `requires_reupload`, and not
  rehydrated. Today a failed reopen deletes the row with only a warning log (silent loss); S4 removes
  that path for the legacy case.
- **API surface.** The collection resource gains an additive status (`ready` or
  `requires_reupload`). The OpenAPI compatibility check must classify the change as additive.
  Document questions in that workspace return a deterministic refusal with error code
  `legacy_index_requires_reupload` and the message "These documents were indexed by a retired
  search backend. Upload the PDFs again to search them." No model call is made.
- **Web UI.** The documents stage shows that message on the collection with the existing upload
  control. No new screen.
- **Streamlit.** If a legacy `vectorstore/` directory exists, it shows the same message and does not
  open it.
- **MCP.** `MCP_VECTORSTORE_DIR` set fails at startup with a message naming the new variable. It
  never starts with document search silently disabled.
- **Never claimed.** No log, API field or audit event says "migrated". The audit vocabulary gains no
  migration event.

**Preservation and deletion.**

- Nothing is deleted at cutover.
- A legacy `vectorstore/` directory is removed only by:
  - workspace deletion;
  - retention expiry;
  - the user deleting the legacy collection, which removes the directory without opening it;
  - the next successful upload into that workspace, after its new index has committed.
- Retention is not extended to ease rollback.

**Rollback consequences.**

- Reverting to a Chroma release makes every index built by the new backend unreadable to it.
  `index_backend = 'sqlite'` is unknown to the old code, and its rehydration drops such rows with a
  warning. That is the old silent-drop behaviour.
- Users must re-upload again.
- A revert also restores orjson and a failing `security` check.
- Rollback is therefore an emergency measure. It needs owner approval, and the release notes must
  say it repeats the re-upload.

## 12. Slices

The slices form one stacked branch series from `main`. Each slice is a separately reviewable pull
request into the previous slice's branch. The series reaches `main` in **one** merge at the top,
because `security` is required and strict and stays red until S5 removes chromadb. No slice is
merged to `main` on its own, and the admin bypass is not used.

Estimates are engineering days for implementation and local verification. CI and review rounds come
on top: allow about one review day per slice.

### S0: architecture and contract (this document)

- **Scope:** ADR 0027 (Proposed), this contract, the reproduced benchmark, the tracking issue.
- **Files:** `docs/adr/0027-…`, this file, two index rows.
- **Acceptance:** owner approval of the ADR and of the decisions in section 15.
- **Effort:** done (about 1 day).
- **Rollback:** discard the branch.

### S1: the store

- **Scope:**
  - `src/documents/sqlite_index.py` (`SqliteDocumentStore`), implementing sections 2–6 and 8.
  - A backend-neutral `src/documents/index_types.py` (`RetrievedChunk`, `metadata_matches`,
    `page_span`), re-exported from the old module so nothing else changes yet.
- **Interfaces:** the existing `DocumentIndex` port and the extra methods in section 1. No caller
  changes.
- **Depends on:** S0 approval.
- **Acceptance:**
  - R10: the contract test passes unchanged, with `sqlite` and `sqlite-keyed` added to its
    parameters.
  - R1–R3 unit tests against the float64 reference.
  - Section 8 encryption tests: create, reopen, restart, wrong key, missing key, keyed-on-plaintext,
    no file recreated after any failure.
  - Canary scans of the main file, `-wal`, `-shm` and journal.
  - Corruption tests: a flipped page, a truncated file, a bad BLOB length, a NaN vector, a wrong
    `format_version`, `scope`, model or dimensions; each fails closed.
  - Lock-registry and live-reader tests.
  - The S1 benchmark run against section 10.
- **Negative controls:** the section 7 list items that apply to the store; each mutation is shown
  to fail a test.
- **Effort:** 2.5–3 days.
- **Review checkpoint:** code review of the store and its tests; benchmark table versus section 10.
- **Rollback:** the module is unused by callers; delete it.

### S2: callers and configuration

- **Scope:**
  - `DOCUMENT_INDEX_BACKEND` gains `sqlite`, which stays non-default until S4.
  - The six direct constructions go through one selector.
  - `RetrievalFilter.chroma_where` becomes `index_where`.
  - `CHROMA_PERSIST_DIR` becomes `DOCUMENT_INDEX_DIR`; MCP gets `MCP_DOCUMENT_INDEX_PATH` with a
    read-only open.
  - The evaluation environment and benchmarks take the backend as a parameter.
- **Files:**
  - `config/settings.py`, `packages/retrieval/service.py`, `apps/api/rehydration.py`,
    `apps/api/feature_routes.py`;
  - `apps/mcp/config.py`, `apps/mcp/server.py`;
  - `src/ui/upload_panel.py`, `src/documents/retriever.py`, `packages/connectors/ports.py`;
  - `packages/evaluation/environment.py`, `scripts/mcp_tool_eval.py`, `scripts/run_benchmarks.py`;
  - docs and `tests/test_runtime_configuration.py`.
- **Depends on:** S1.
- **Acceptance:**
  - Every caller works on `chroma`, `sqlite` and `pgvector`.
  - An unknown backend value fails closed.
  - An old variable name fails closed with a message.
  - The MCP read-only open cannot write: a write attempt fails, and so does a hot journal.
- **Negative controls:** an unknown backend; a path outside the workspace; MCP pointed at a
  directory instead of a file.
- **Effort:** 1–1.5 days.
- **Rollback:** the backend value `chroma` still works.

### S3: parity and quality evidence

- **Scope:**
  - Run the section 7 gates on both backends.
  - Add `precision@k` reporting (report-only).
  - Run `evals/v1` and the benchmarks on both backends.
  - Commit the parity tests and negative controls.
  - Prepare any `evals/v1` baseline change with a per-case diff and reason, for owner approval.
- **Files:** `tests/` (parity and negative controls), `packages/evaluation/retrieval.py`
  (precision reporting only), `docs/operations/benchmarks.md` (new table), and possibly
  `evals/v1/baseline.json` (approval required).
- **Depends on:** S2.
- **Acceptance:** R1–R10 hold; section 10 thresholds hold; the `check_all --full` gate is green
  apart from `security`.
- **Negative controls:** section 7, all items.
- **Effort:** 1–1.5 days.
- **Review checkpoint:** **owner review of the parity report and of any baseline change.** If any
  performance threshold fails, stop here and bring the FAISS fallback decision to the owner.
- **Rollback:** none needed; nothing user-facing has changed.

### S4: cutover

- **Scope:**
  - Default `DOCUMENT_INDEX_BACKEND=sqlite`.
  - Section 11 detection and behaviour: API status field, refusal, UI message, Streamlit and MCP
    messages.
  - File deletion on collection delete.
  - Docs: data classification, threat model, `responsible-ai.md`, operations, release note.
  - ADR 0021 marked Superseded, only once the encryption tests pass.
- **Files:**
  - `config/settings.py`, `apps/api/repository.py`, `apps/api/models.py`, `apps/api/routes.py` or
    `feature_routes.py`;
  - the generated OpenAPI and `apps/web` documents stage;
  - `src/ui/upload_panel.py`, `apps/mcp/config.py`;
  - `docs/governance/data-classification.md`, `docs/security/threat-model.md`,
    `docs/governance/responsible-ai.md`, `docs/adr/0021-…` (status line only),
    `docs/architecture/definition-of-done.md` (#16 row), operations docs.
- **Depends on:** S3 and owner review.
- **Acceptance:**
  - Restart, rehydration, deletion and expiry tests pass on the new default.
  - A legacy collection is never dropped silently, never reported as migrated, and its directory
    is never read.
  - The OpenAPI check reports the change as additive.
  - The web unit and mocked browser tests cover the message.
  - Keyed deployments create encrypted indexes; the canary scan passes.
- **Negative controls:**
  - a legacy row with a deleted `vectorstore/` directory is still marked legacy;
  - a legacy directory with no row is never opened;
  - a keyed restart with the key removed fails closed and keeps the file.
- **Effort:** 1.5–2 days, including the small web change.
- **Rollback:** set `DOCUMENT_INDEX_BACKEND=chroma` (still installed at this point).

### S5: dependency removal and integration

- **Scope:**
  - Remove chromadb from `requirements.txt` and both locks; delete `src/documents/vector_store.py`
    and the Chroma test parameters.
  - Remove the four chromadb `--ignore-vuln` entries and the Chroma-only environment settings.
  - Drop the obsolete H1 code from #248 if it has merged by then (otherwise it never lands).
  - `chroma` as a backend value fails closed with a message.
- **Files:**
  - `requirements*.txt`, `requirements.lock`, `requirements-streamlit.lock`;
  - `.github/workflows/ci.yml` (ignores only), `Dockerfile.api`, `Dockerfile.streamlit`,
    `compose.yaml`;
  - `src/documents/vector_store.py` (deleted), tests and docs.
- **Depends on:** S4.
- **Acceptance:** section 13 checks pass, and every required check is green on the series head.
- **Negative controls:** `pip-audit` on the pre-S5 lock still fails on orjson, which shows the green
  result is earned.
- **Effort:** 0.5–1 day.
- **Rollback:** revert the integration merge (section 11, rollback consequences).

**Total:** about 7–9.5 engineering days plus review, against the 6–8 days estimated before S0. The
increase covers the legacy-status API field, the encryption tests and the parity suite that S0 made
explicit. Two calendar weeks is realistic only with prompt review at the S3 checkpoint.

## 13. Dependency removal and reproducibility

- S5 removes `chromadb` from `requirements.txt`, then regenerates `requirements.lock` and
  `requirements-streamlit.lock` with the existing lock procedure. Both must contain neither
  `chromadb` nor `orjson`.
- A dry-run resolve of each lock in a clean virtual environment on Python 3.12 and 3.14, Linux and
  Windows, must not pull `orjson` back in (`pip install --dry-run --report`), and
  `pip check` must pass.
- `pip-audit --strict` on `requirements.lock` passes with the four chromadb `--ignore-vuln` entries
  removed and no new ones. The Streamlit lock is outside the `security` job by documented policy
  (`docs/operations/streamlit-developer-environment.md`); it is checked by the dry-run resolve only.
- The API and Streamlit images build and pass Trivy with no new `.trivyignore` entries.
- `ANONYMIZED_TELEMETRY` and other Chroma-only settings leave the Dockerfiles, Compose files and
  documentation. `CHROMA_PERSIST_DIR` and `MCP_VECTORSTORE_DIR` fail closed with a message naming
  their replacement instead of being silently ignored.

## 14. Platforms

Linux and Windows, CPython 3.12 (images) and 3.14 (CI matrix and local). NumPy and `sqlcipher3`
are already in both lockfiles and installed on every CI leg. macOS is not a supported target.

## 15. Owner decisions required before S1

1. **Approve ADR 0027 and this contract**, or return changes. S1 does not start without it.
2. **Performance thresholds (section 10).** Confirm them, or set others, before S1's benchmark is
   judged.
3. **Parity tolerance (section 7).** Confirm 1e-6, the rank rule for near-ties, and that `precision@k`
   is report-only.
4. **Legacy workspaces (section 11).** Confirm:
   - fail closed with the stated message;
   - the additive `requires_reupload` status on the collection resource (an API change);
   - deleting the legacy directory after the next successful upload into that workspace.
5. **Release note wording** for users who no longer hold their PDFs.
6. **Encryption posture.** Keep "SQLCipher when keyed", matching every other C2 store. Requiring a
   key outside local mode is left to DEP-1 (#159). Confirm.
7. **ADR 0021.** Confirm that the waiver lapses only after S4's encryption tests pass. If S4 will not
   land by 2027-01-31, an extension is a separate owner decision.
8. **Branch strategy.** Confirm the stacked series merged once at the top, and the order relative to
   #246, #248 and #247 in the security integration plan.
9. **Reviewers.** Name who reviews at the S1 and S3 checkpoints. The S3 parity report and any
   `evals/v1` baseline change need the owner.
