# Local exact document index: S0 implementation contract

Status: **Accepted** with [ADR 0027](../adr/0027-local-exact-document-index.md) (owner approval,
2026-12-13, of revision 2 at `09caf39`, with the clarifications recorded in section 15;
[#250](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/250)). Acceptance
authorizes staged implementation; it is not a claim that anything is implemented, verified or
approved for production. The measurements in section 9 come from a throwaway prototype outside the
repository and are evidence for this decision only.

Words used here: **index** means one workspace's document index (one SQLite file). **Legacy index**
means a Chroma directory or a collection whose recorded backend is `chroma`. **Keyed** means
`APP_ENCRYPTION_KEY` is configured. **SEC-2 S1–S5** are this workstream's slices; they are unrelated
to EVAL-2 S4 or any other workstream's slice numbers. The cutover slice is always called SEC-2 S4.

Revision 2 (2026-12-12) applies the owner's S0 review: the vector cache design (section 5.1), the
parity tolerance and precision safeguard (section 7), the mandatory production key and exception
handling (section 8), the benchmark procedure (section 10), the release note (section 11), the
integration plan (section 12), review ownership (section 16) and a revised estimate. The
benchmark scripts and raw results are preserved in
[`evidence/local-exact-document-index-s0/`](evidence/local-exact-document-index-s0/README.md).

## 1. Current interface and responsibilities

The `DocumentIndex` port (`packages/connectors/ports.py`) declares `replace_chunks`, `query`,
`reset` and `close`. Callers also rely on more than the port declares:

| Method | Used by | Contract the new backend must keep |
|---|---|---|
| `replace_chunks(chunks, batch_size=64)` | `packages/retrieval/service.py`, Streamlit upload panel, evaluation environment, benchmarks | Embed every chunk **before** touching storage; then replace the whole index atomically. Any failure leaves the previous index intact and readable. |
| `query(question, top_k=4, max_distance=None, where=None)` | `DocumentRetriever` | Empty or blank question returns `[]`. Empty index returns `[]`. Returns at most `min(top_k, matching count)` chunks, best first, each with `text`, `metadata`, `distance` and `relevance_score = clamp(1 − distance, 0, 1)`. Chunks with `distance > max_distance` are dropped. `where` is `{"filename": str}` or `None`. |
| `lexical_search(question, limit, *, filename, page_min, page_max)` | `DocumentRetriever` hybrid stage | BM25 over the **current** contents, never a stale copy; filter by `metadata_matches`; relevance `score / (score + 4)`. |
| `count()` | rehydration (`open_existing`), the retriever's page-range path, tests | Current number of chunks. |
| `current_generation()` and the `expected_generation=` keyword on `query` and `lexical_search` (**new**, SEC-2 S1) | `DocumentRetriever` (section 5.1, item 9) | Returns the committed generation. A call given `expected_generation` that reads a different one raises `IndexGenerationChanged` instead of answering. Other backends accept and ignore the keyword. |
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
| `content_digest` | SHA-256 over an unambiguous, length-prefixed encoding of every other `index_meta` value except the timestamps, then, in position order, each row's `position`, `chunk_id`, `filename`, `content`, canonical `metadata` (which carries page and chunk metadata) and `embedding` bytes (owner clarification, 2026-12-13). It detects corruption; it is unkeyed and is **not** authentication (section 8) |
| `generation` | integer, incremented by every committed replacement, reset or retirement |
| `index_id` | random 128-bit hex, created with the file and never changed; distinguishes a recreated file at the same path from the old one (section 5.1) |
| `state` | `active` or `retired`; a retired index answers nothing (section 5.1, item 9) |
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
  float32). The query vector is normalised at query time the same way. A zero stored vector is
  stored as zeros and scores `distance = 1.0` against everything, as Chroma does. A zero query
  vector scores `distance = 1.0` against every row, so the default `max_distance` of 0.7 returns
  `[]`. A stored vector with NaN or infinity fails the replacement; a query vector with NaN or
  infinity fails the call. Neither ever produces a NaN distance (Chroma's behaviour there is
  undefined; ours is explicit).
- **Dimension.** Every vector in one replacement, and every query vector, must have the index's
  `dimensions`; otherwise the call fails closed.
- **Ranking.** Sort by `(distance ascending, position ascending)`. The result must equal a full
  stable sort of all candidates by that key; a partial selection (for example `argpartition`) may be
  used only if it includes every candidate tied with the k-th distance before the final sort.
- **Determinism.** Same index, same query vector, same platform build: identical ids, order and
  distances on every call. Identical stored vectors must give bitwise-identical distances, so exact
  ties are decided by `position` alone (measured on the reference machine: 0 differences in 200
  queries per configuration). If a platform's BLAS breaks that, SEC-2 S1 changes the kernel
  rather than the rule. Across platforms (Windows and Linux, different BLAS paths) distances may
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
- `DocumentRetriever` (dense stage, 0.75/0.25 re-score, RRF fusion, deduplication, reranker) keeps
  its ranking logic unchanged through SEC-2 S1–S5. Its one change is the generation check of
  section 5.1, item 9, so that a hybrid result never mixes two generations.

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
files, and it cannot run crash recovery, so it fails closed on a hot rollback journal or any state
that needs recovery. SQLite may create the volatile `-shm` and an empty `-wal`; MCP never writes
index data (section 15, decision 12, which replaced "fails closed while a hot journal exists").

**Not supported.** Several hosts sharing one index file, network file systems, or more than one
writer process per index. Multi-host deployment uses pgvector (ADR 0018). Nothing in S1–S5 adds a
server, queue or distributed lock.

**Isolation.** The file path is derived server-side from validated tenant and workspace ids (existing
`_TENANT_DIR`/`_WORKSPACE_DIR` checks). `index_meta.scope` must equal the expected scope on every
open, so a mis-wired path fails closed instead of answering from another workspace. Callers never
supply a path.

**Memory.** Decoded vectors live in the process-wide cache of section 5.1, under one memory
ceiling. One maximum-size entry is 7.7 MB at 5,000 × 384 and 20.5 MB at 5,000 × 1,024.

### 5.1 In-memory vector cache (required; design fixed before SEC-2 S1)

The cache holds decoded, normalised vectors, so that a query does not re-read every BLOB. Without
it, every query takes the uncached path (61 ms unkeyed, 177 ms keyed at 5,000 × 384), which fails
P1–P3 (section 10). The cache is derived state: SQLite is the only source of truth, and the cache
never decides which generation is current.

**This is not PERF-1.** The cache holds index vectors only. It never stores questions, question
embeddings, answers, prompts or model output, and nothing is looked up by question similarity. The
semantic answer cache (PERF-1, #240, ADR 0026) stays parked; this work does not start, enable or
approximate it.

**Encrypted persistence is not encrypted memory.** With a key, the file, `-wal`, `-shm` and journal
are encrypted (section 9.5). The cache, SQLCipher's page cache and each query's result rows are
plaintext in process memory. A process memory dump, core file, swap or page file, or a debugger with
the process's privileges can read them. This is the same exposure `app.db` and `content.db` have
today. Embeddings can reveal information about the text they encode, so cached vectors are treated as
C2 content. Controls such as disabling core dumps or encrypting swap are deployment controls for
DEP-1 (#159), not part of SEC-2.

1. **Ownership and lifecycle.**
   - One process-wide `VectorCache` in `src/documents/sqlite_index.py`, created on first use and
     guarded by its own lock. It is never shared between processes and never written to disk.
   - Store objects do not own matrices. A call takes a reference to its own entry and drops it when
     the call returns.
   - An entry is created by the first query after an open or after a new generation. It is removed
     by invalidation (item 7) or eviction (item 6). `close()` on the last open store for a path
     removes that path's entries. Process exit releases everything.
2. **Tenant and workspace isolation.**
   - The cache key is `(resolved index path, index_id, scope, generation, embedding_model,
     dimensions, format_version)`. Path and scope are derived server-side (section 5, Isolation);
     callers cannot supply either.
   - Lookup is exact on the whole key. There is no lookup by scope, prefix or model, no "nearest"
     key, and no shared matrix between indexes, even when their content is identical (the same PDF
     uploaded to two workspaces gives two entries).
   - A miss loads from the store's own file or fails closed. It never falls back to another entry,
     workspace or backend. An entry whose recorded scope differs from the caller's is a defect: the
     call fails closed as `index_scope_mismatch`, and the entry is dropped.
3. **Identity, generation and embedding configuration.**
   - An entry records its full key, `chunk_count`, and whether the file is keyed. It never records
     the key or anything derived from it.
   - Before use, the call checks the following, and does not use the entry if any differs:
     - the entry's `index_id` and `generation` equal those read in the call's own read
       transaction (item 9);
     - its model and dimensions equal the configured embedder's.
   - `index_id` stops a stale entry from matching a file deleted and recreated at the same path,
     whose `generation` restarts.
4. **Process-wide memory ceiling.**
   - New setting `DOCUMENT_INDEX_CACHE_MAX_MB`: proposed default 256, accepted range 32–4,096. Any
     other value fails startup.
   - 256 MB holds about 33 maximum-size indexes at 384-d, or 12 at 1,024-d.
   - The minimum, 32 MB, is above the largest single entry the configuration allows (5,000 × 1,024 ×
     4 bytes ≈ 20.5 MB, plus the position and filter arrays). One maximum-size index therefore
     always fits.
   - The ceiling is enforced on accounted bytes (item 5) before memory is allocated, not after.
   - **What the ceiling covers (owner clarification, 2026-12-13).** It bounds accounted cache
     allocations, not total process memory. Accounted bytes are resident entries, reservations for
     loads in progress (including concurrent loads of different indexes), and evicted entries still
     held by an in-flight reader (eviction does not count as releasing them). Outside it, and
     bounded separately: each query's temporaries (the distance and order arrays, about 12 bytes
     per row, plus the query vector) and the uncached path of item 6, which streams rows in fixed
     blocks so its per-call allocation does not grow with the matrix size. Native allocations
     (SQLCipher page cache, BLAS, the Python heap) are outside it and appear in the peak
     working-set measurements (C2). DEP-1 validates the ceiling against the deployment's memory
     budget.
5. **Per-index memory accounting.**
   - An entry's size is the sum of the `nbytes` of the arrays it holds:
     - the float32 matrix (`rows × dimensions × 4`);
     - the int64 positions;
     - the int32 filename codes;
     - the encoded length of the filename dictionary.
   - Chunk text, metadata and ids are not cached. They are fetched from SQLite for each result.
   - The loader reserves `rows × (dimensions × 4 + 12)` bytes, computed from `index_meta` before
     reading, and corrects the figure after the load.
   - `bytes_in_use` includes evicted entries still referenced by an in-flight call. They stop
     counting when the last reference is dropped.
6. **Bounded eviction and memory pressure.**
   - Least-recently-used entries with no references are evicted until the reservation fits.
   - If it still does not fit, because every remaining byte is referenced by in-flight calls, the
     call is answered from the uncached path and counted as `admission_rejected`. The uncached
     path reads and scores rows in fixed-size blocks (512 rows), so a call holds at most one block
     plus the per-row distance array, whatever the index size; concurrent uncached calls are bounded
     by the number of request threads, and each allocation is released on return. Distances are
     bitwise identical on both paths. The call is never answered from another entry, and the
     ceiling is never raised.
   - A `MemoryError` while loading or computing is a resource failure, not a corrupt index:
     - the reservation is released and no entry is inserted;
     - the call fails as `index_resource_exhausted`, with the original exception chained;
     - the file is not marked unreadable (section 8, exception mapping).
   - Eviction never touches SQLite and never changes results, only latency.
7. **Invalidation.**

   | Event | Cache action |
   |---|---|
   | Replacement or `reset()` committed | `generation` changes. Entries for the path are dropped after `COMMIT` returns (item 10). |
   | Collection delete (file removed in SEC-2 S4) | Retirement (item 9). Entries dropped before the file is removed. |
   | Workspace deletion or retention expiry | Retirement, then `close()`, then the existing directory removal. |
   | Configuration change (embedding model, dimensions, format version, key) | Takes effect only at process start, when the cache is empty. The key fields also make any old entry unusable. |
   | Replacement rolled back | Nothing inserted or invalidated (item 10). |
   | `COMMIT` outcome unknown (it raised) | All entries for the path dropped; the next call re-reads SQLite (item 10). |
   | Integrity failure on load | No entry; the call fails closed. |

8. **SQLite and cache consistency.**
   - A load reads `index_id`, `generation`, `state`, `chunk_count`, `dimensions` and every row
     inside one read transaction. The entry therefore matches exactly one committed generation.
   - The load checks:
     - row count equals `chunk_count`;
     - every BLOB is exactly 4 × `dimensions` bytes;
     - every value is finite.

     Any failure inserts nothing and fails closed.
   - `content_digest` is verified at open and at rehydration (section 6). The cache never writes to
     SQLite.
9. **Concurrent queries and replacement; linearization.**
   - **Locking.** Within one process, every operation on a path runs under that path's `RLock`
     (section 5):
     - a query holds it from the start of its read transaction until its result rows are fetched;
     - a replacement, reset or retirement holds it from `BEGIN IMMEDIATE` until after `COMMIT`
       and the cache update.
   - **Linearization point of a replacement:** the successful return of its `COMMIT`, which
     persists the incremented `generation`. Across processes, SQLite's WAL commit order gives the
     same point.
   - **What an in-flight query sees:** exactly the generation committed when its read transaction
     began.
     - In one process, the lock puts a query entirely before or entirely after a replacement.
     - In another process, a query whose snapshot predates the commit returns the old generation
       in full; its linearization point is its snapshot start.
     - No query mixes rows of two generations, because the vectors, positions and result rows all
       come from one snapshot.
   - **Hybrid retrieval spans two calls** (`query`, then `lexical_search`). `DocumentRetriever` does
     the following:
     1. reads `current_generation()`;
     2. passes it as `expected_generation` to both calls;
     3. checks it once more after fusion.

     On any `IndexGenerationChanged`, or a mismatch at the final check, it retries once, then
     returns no evidence. The answer path then gives its "no evidence" refusal without a model call.
   - **Retirement** (collection delete, workspace deletion, expiry):
     1. take the path lock;
     2. `BEGIN IMMEDIATE`; delete every row; set `state = retired`; increment `generation`;
        `COMMIT`;
     3. drop the path's cache entries;
     4. close the connection;
     5. remove the file or directory by the existing path.

     Because retirement is a commit, another process sees it on its next call: the new generation
     makes its cache entry unusable, and `state = retired` makes the call fail closed as
     `index_retired`. This holds even where the OS lets a deleted file stay open. A store object for
     a retired path fails closed without reopening the file.
   - **Residual window, stated rather than hidden.** The model call that writes the answer runs
     after retrieval, outside the index lock. A deletion that lands during that model call does not
     recall evidence already retrieved. The final generation check (step 3 above) narrows the
     window to the model call and the response. The same is true of tabular results today.
10. **No stale publication after invalidation, and no failed generation.**
    - The writer never inserts into the cache. An entry is created only by a reader loading
      committed data (item 8). A rolled-back or failed transaction's generation exists only inside
      that transaction, so it can never be cached or served.
    - Insertion is conditional. Under the cache lock, the loader inserts only if:
      - the path is not retired; and
      - the path's invalidation counter has not changed since the load began.

      Otherwise the loaded data is discarded.
    - If `COMMIT` raises, the outcome is treated as unknown: every entry for the path is dropped,
      and the next call reads `generation` from SQLite. The cache never serves a generation SQLite
      has not committed, and never keeps serving one SQLite has replaced.
    - After retirement, no call answers from that path. A new upload creates a new file with a new
      `index_id`.
11. **Restart and reconstruction.**
    - The cache is empty at process start, and nothing is persisted or warmed.
    - The first query on each index loads it; this cost is inside P5.
    - Rehydration checks (section 6) do not depend on the cache. Losing the cache never loses data.
12. **Malformed or incompatible vectors.**
    - The loader rejects any of the following, with no partial entry:
      - a wrong BLOB length;
      - a non-finite value;
      - a row count that does not match;
      - a `dtype`, `byte_order`, `metric`, `normalization` or `format_version` other than the
        section 2 values.
    - An `embedding_model` or `dimensions` that differs from the configured embedder fails as
      `index_model_mismatch`.
    - A query vector of the wrong dimension, or with a non-finite value, fails before the cache is
      touched.
13. **Content-free observability.**
    - Through the existing content-free observability (ADR 0007), the cache reports only the
      values below. They are process-wide aggregates across tenants, so (owner S2 review,
      2026-12-13) they are service-level metrics sampled at scrape time
      (`bi_document_index_cache_*` on `/metrics`, fixed label values), not request-span
      attributes:
      - counters: `hits`, `misses`, `loads`, `evictions`, `admission_rejected`;
      - `invalidations`, with a closed `reason` enum (`replace`, `reset`, `retire`,
        `commit_unknown`, `integrity`, `close`);
      - the `load_ms` duration;
      - gauges: `bytes_in_use`, `entries`, `ceiling_bytes`.
    - Never reported: path, scope, tenant or workspace id, filename, chunk id, text, vector values,
      digest, `index_id` or key.
    - Adding these fields updates the metric families and their tests; the telemetry allowlist
      admits none of them. A test feeds canary filenames and text through a load, an eviction
      and a retirement, and asserts that the canaries are absent from telemetry, logs, audit and
      the scraped metrics.
14. **Peak-memory and concurrency benchmarks** (measured in SEC-2 S1; gated in S3; section 10
    gives the thresholds):
    - **C1:** accounted bytes never exceed the ceiling. This is a test, not a benchmark: ceiling
      32 MB, 10 maximum-size indexes queried in random order.
    - **C2:** peak working-set increase with 1, 8 and 32 maximum-size indexes open at the default
      ceiling.
    - **C3:** eviction churn. Queries go round-robin over more indexes than fit; report per-call
      p50 and p95, with no errors.
    - **C4:** 8 query threads over 4 indexes while another thread replaces one index every 500 ms,
      keyed and unkeyed. No errors, and no result containing chunk ids from two generations; a
      generation log recorded by the writer checks this.
    - **C5:** retirement during concurrent queries, in the same process and from a second process.
      Once retirement returns, no call returns rows from that index.
    - **C6:** a fault injected at `COMMIT`. No call ever returns an uncommitted generation.

## 6. Lifecycle, recovery, versioning and corruption

| Event | Behaviour |
|---|---|
| Upload (whole-index replacement) | Section 5. The collection row in `metadata.db` is written only after the commit succeeds (current order in `feature_routes.py`). |
| Crash during replacement | SQLite rolls the transaction back on the next read-write open. The old index is intact. If the crash fell between the index commit and the metadata row, the next upload or workspace removal replaces or deletes the orphan file. |
| Restart (rehydration, ADR 0022) | Open with the recorded backend; check `user_version`, `index_meta` (format, scope, model, dimensions, dtype, byte order, metric), `chunk_count == count(*) == recorded chunk_count`, every BLOB length, and `content_digest`. Any mismatch fails closed as `index_unreadable` (section 8). |
| Collection delete (UI-5) | Retirement (section 5.1, item 9), then SEC-2 S4 deletes the file when the collection is removed. |
| Workspace delete or expiry | Retirement, then `close()`, then the existing directory removal. |
| Unknown or newer `format_version` | Fail closed. Format changes are handled by re-indexing; there is no in-place migration in this ADR. |
| Corruption | Plaintext: `PRAGMA quick_check`; keyed: `PRAGMA cipher_integrity_check` (section 8 explains why). Either reporting a problem, a decode error, or any exception while opening or verifying fails closed. The file is kept for inspection; it is removed only by the normal delete and expiry paths. |
| Retention | Unchanged: `SESSION_RETENTION_HOURS` (default 24, any positive value, sliding on use). Expired workspaces are removed lazily, at startup and on workspace create and list. |

Failure categories are names only: `index_unreadable`, `index_scope_mismatch`, `index_model_mismatch`,
`index_format_unsupported`, `index_key_mismatch`, `index_key_required`, `index_retired`,
`index_resource_exhausted` and `legacy_index_requires_reupload`. No path, key, content or SQL
appears in logs, telemetry or audit (ADR 0007 allowlists). Every category means "no document
evidence", and none leads to a model call:

- `index_resource_exhausted` is reported as a temporary service error;
- every other category gets the answer path's deterministic refusal.

## 7. Retrieval parity and quality criteria (gates for S3)

**Ground truth.** The float64 reference is ground truth. It is an exact brute-force calculation,
independent of the store's code path:

- take the stored float32 unit vectors and the float32 normalised query, widen both to `float64`;
- compute `1 − dot`;
- do a full stable sort by `(distance, position)`.

Chroma is not the reference: its HNSW is approximate (section 9.4).

**Semantics preserved.** All of the following stay as they are today:

- cosine distance (section 3);
- filtering before ranking (section 4);
- deterministic ties by `position`;
- stable `chunk_id`s;
- the hybrid, RRF and reranker behaviour of `DocumentRetriever`;
- the `evals/v1` baseline.

**Tolerance τ = 1e-6, absolute, on cosine distance.**

- **Absolute, not relative or combined.** Distances lie in [0, 2], and float32 error is absolute in
  size. A relative bound would be meaninglessly tight near distance 0, for near-duplicate chunks.
- **Margin.** The worst measured float32-to-float64 difference was 2.6e-7, over 200 queries each at
  384-d and 1,024-d on random and clustered vectors (2026-12-12, reference machine). That is about
  4× inside τ.
- **Where τ applies:**
  - **Distances:** `|distance_store − distance_ref| ≤ τ` for every returned chunk.
  - **Scores:** `relevance_score = clamp(1 − distance, 0, 1)` differs by at most τ, because
    clamping cannot widen a difference.
  - **Ranks:** each of two chunks may be off by up to τ, so they can legitimately swap only if their
    reference distances differ by at most **2τ**. Outside such near-tie groups the order must equal
    the reference exactly.
  - **Top-k membership:** the returned set may differ from the reference only by chunks whose
    reference distance is within 2τ of the reference k-th distance.
  - **Distance threshold:** a chunk may fall on the other side of `max_distance` only if its
    reference distance is within τ of `max_distance`. A chunk exactly at `max_distance` is kept,
    because only `distance > max_distance` is dropped.
  - **Exact ties** (bitwise-equal store distances): ordered by `position` with no tolerance (R2).

| ID | Criterion | Threshold |
|---|---|---|
| R1 | Store vs float64 reference, every query in the parity suite | `|distance − reference| ≤ τ` for every returned chunk; ordered `chunk_id`s identical to the reference except within near-tie groups (reference distances within 2τ), where any order is allowed; top-k membership as defined above |
| R2 | Ties | Bitwise-equal store distances ordered by `position`. A seeded duplicate-vector test (duplicates at scattered positions) proves equal distances and position order |
| R3 | Repeatability | 100 repeats of the same query on one platform give byte-identical results |
| R4 | Cross-platform | On Windows and Linux CI, each platform satisfies R1 against the same reference; the two platforms' distances differ by at most 2τ |
| R5 | Filename filter | Equals the reference computed on the filtered subset under R1's rule, including the empty result and filters matching fewer than k rows |
| R6 | Distance threshold | Same accept/reject set as the reference at `0.7`, and at the contract test's `0.01` and `2.0`, except for chunks within τ of the threshold |
| R7 | `evals/v1` retrieval cases | Every committed retrieval case passes. `recall_at_k`, `mrr`, `rerank_recall_at_k` and `rerank_mrr` meet `retrieval_metrics_min` **and** are not lower than the S0 Chroma values in section 9 |
| R8 | Precision (reported and safeguarded) | `precision@k` is reported per case and in aggregate for both backends. Precision safeguard below |
| R9 | Hybrid and reranker | `dense_control` expectations unchanged; the hybrid and reranked runs pass the existing contract and evaluation cases |
| R10 | Shared contract | `tests/test_document_index_contract.py` passes **unchanged**, with the new backend added to its parameters (Chroma stays until SEC-2 S5) |

**Precision non-regression safeguard (R8).** This introduces no new numeric threshold. It compares
each case with the same case on Chroma at S0:

- **Per case.** `precision@k` on the new backend must not be lower than Chroma's for that case,
  unless every lost relevant chunk is explained by one of two causes:
  1. **Near tie.** The lost chunk and the chunk that replaced it are a near-tie under R1's 2τ rule.
  2. **Exact correction.** By the float64 reference, the replacing chunk is closer to the query than
     the lost one. In other words, Chroma's HNSW returned a chunk exact search correctly ranks lower.
- **Aggregate.** Aggregate `precision@k` must not be lower than the S0 Chroma value (0.6), except by
  the amount the per-case explanations cover.
- **Exact corrections go to the owner.** Each one is listed in the S3 parity report with the case,
  both chunk ids, both reference distances and the labels. The owner decides whether the case's
  labels need review. No label or baseline changes without that decision.
- **Anything unexplained** is a defect to fix in SEC-2 S1–S3, not a reason to re-baseline.

**Deterministic cases** (SEC-2 S1 commits the store-level cases; S3 the parity and retriever-level
ones; every case uses seeded data, synthetic text and no network):

| Case | Expected |
|---|---|
| Exact ties: identical vectors at positions 3, 7, 1,234, 2,500, 4,999 | Bitwise-equal distances; order 3, 7, 1,234, 2,500, 4,999 |
| Near ties: pairs at reference distance gaps of 0.5τ, τ, 2τ and 4τ | Either order allowed at ≤ 2τ; reference order required at 4τ |
| Duplicate vectors with different `chunk_id`s | Both returned when within k; order by position |
| Zero-norm stored vector | Distance exactly 1.0, never NaN; ranked after every distance below 1.0; ties by position |
| Zero-norm query | Every distance 1.0; `[]` at `max_distance` 0.7 |
| NaN, +∞ or −∞ in a stored vector | Replacement fails; previous index and its generation still served |
| NaN or ∞ in a query vector | The call fails closed; no result; no cache change |
| Wrong dimension: one stored vector, mixed dimensions in one replacement, or a query vector | Replacement fails / call fails closed |
| Malformed serialized vector: BLOB of 4d − 1, 4d + 4 or 0 bytes; `dtype` or `byte_order` other than `float32` / `little` | Open or load fails closed as `index_unreadable` or `index_format_unsupported`; no cache entry |
| Empty index; blank question | `query` → `[]`; `lexical_search` → `[]`; `count()` → 0 |
| Filename filter: match, no match, fewer matches than k, unsupported `where` key | Reference result on the subset; `[]`; all matches; `ValueError` |
| Metadata and page-range filtering | Post-filter output identical to today's `DocumentRetriever` on the same candidates |
| Top-k boundaries: k = 0, 1, n − 1, n, n + 1 and very large; ties straddling the k-th place | `[]` at k = 0; `min(k, n)` results; tied rows at the boundary taken in position order |
| `max_distance` boundaries | A chunk exactly at the threshold is kept; within τ follows the R6 exception |
| Cross-workspace isolation: two workspaces with the same PDF (same `chunk_id`s) | Each returns only its own rows; two cache entries; a scope-swapped file fails closed; retiring one leaves the other intact |
| Replacement, including identical content | `generation` increments; only new-generation ids returned; BM25 cache rebuilt |
| Failed replacement: fault at embedding, insert, digest or `COMMIT` | Previous generation served; no cache entry for the failed one (section 5.1, item 10) |
| Delete and expiry | `index_retired` from an existing store object, in the same process and in a second process; no rows returned after retirement returns |
| Recreated file at the same path | New `index_id`; an old entry is never used |
| Concurrent reads and writes | Cache benchmarks C4–C6 run as tests at reduced size: no errors; no mixed-generation result; no uncommitted generation |
| Cross-process | A second process sees a replacement on its next call and a retirement as `index_retired` |

**Negative controls.** Each must fail when its defect is injected; SEC-2 S3 commits them as tests,
and S1 runs those that apply to the store:

- a perturbed ranking (two results swapped outside a near-tie group) fails R1;
- a wrong tie-break (descending position) fails R2;
- a filter applied after top-k fails R5 on a seeded case where it matters;
- an un-normalised stored vector fails R1;
- a dropped `generation` check fails the live-reader contract test;
- a cross-scope open (scope A's file opened as scope B) fails closed;
- a recorded chunk count of n + 1 fails rehydration;
- a cache key without `index_id` serves a recreated file's stale entry, and the recreated-file case
  fails;
- a writer that inserts into the cache before `COMMIT` fails the failed-replacement case;
- a retirement that only closes, without committing `state = retired`, fails the second-process
  case;
- a `MemoryError` from NumPy mapped to `index_key_mismatch` fails the section 8 classification
  test;
- an R1 rank rule using τ instead of 2τ rejects a legitimate near-tie in the near-tie case (this
  shows the 2τ rule is necessary, not loose).

**Baselines.** `evals/v1` and its baseline are not changed by this contract. They change only if a
case's observable output changes for a documented reason (for example, an exact result where HNSW
was approximate). That needs the per-case diff, the reason and owner approval
(`docs/governance/evaluation.md`). A metric below its threshold is a defect to fix, never a reason
to re-baseline.

## 8. Encryption (ADR 0021) and keys

- **Rule.** Keyed: open through `src/storage/encrypted_sqlite.connect(path, encryption_key=key)`
  (SQLCipher 4, raw 32-byte key, set before any statement). Not keyed: stdlib `sqlite3`. This is
  the existing rule for `app.db` and `content.db`; no new mechanism, key, KDF or secret store.
- **No plaintext fallback.** Each failure below is `index_key_mismatch` and never leads to creating,
  overwriting or deleting the file:
  - keyed open of a plaintext index; unkeyed open of an encrypted index; wrong key;
  - a replacement whose existing file cannot be opened with the current key configuration (the user
    deletes the collection first, which removes the file without reading it).
  - "Incompatible" includes a key that is valid but meets a SQLCipher file format or KDF version the
    installed build cannot read.
- **Exception mapping (narrow, diagnostics kept).** SQLCipher 4.12 raises
  `DatabaseError("file is not a database")` for a wrong or missing key. It raises `MemoryError` for a
  write with a wrong key, and for `PRAGMA integrity_check` on a corrupted keyed file (measured,
  section 9.5). The store therefore:
  - **Catches the SQLite/SQLCipher `DatabaseError` family only.** It maps these from open, verify,
    read and write calls to the section 6 categories. The original is chained (`raise … from exc`),
    so its type and traceback survive.
  - **Treats `MemoryError` as a key or corruption failure only when both hold:**
    1. it was raised by a SQLCipher statement on a keyed connection; and
    2. a classification probe on a fresh connection confirms a key or HMAC failure. The probe is
       `PRAGMA cipher_integrity_check` with the configured key, or a key-check read that raises
       `DatabaseError`.

    Otherwise the original `MemoryError` propagates unchanged, or as `index_resource_exhausted`
    from the cache path (section 5.1, item 6). The file is not marked unreadable.
  - **Never maps a `MemoryError` from NumPy, the cache or other non-SQLCipher code** to a key or
    corruption category. There is no blanket `except Exception` and no `except MemoryError: pass`.
  - **Logs the category, the exception class name and the SQLite extended error code only.** Never
    the path, key, SQL with values, or row content. SQLCipher's own stderr lines are checked in
    SEC-2 S1 (section 9.5).
  - **Never lets a failed open lead a later call to create, overwrite or delete the file.**
  - **Tests (SEC-2 S1):**
    - a wrong-key write is classified as key mismatch;
    - an `integrity_check` on a corrupt keyed file is classified as corruption;
    - an injected `MemoryError` from the NumPy load, and one from a SQLCipher call on a healthy
      file, both propagate as resource failures, never as key or corruption failures.
- **Plaintext exposure (measured).** With a key, the main file, `-wal`, `-shm` and rollback `-journal`
  contained neither the text canary nor the vector bytes, while open and after close. A backup from
  a keyed database to an unkeyed one is refused by SQLCipher. The locked build has
  `TEMP_STORE=2` (temporary tables in memory unless a pragma overrides it); S1 asserts
  `temp_store` is not `FILE`.
- **Metadata and vectors** are in the same encrypted file; no sidecar or index file exists. Memory
  is not encrypted (section 5.1).
- **Confidential production persistence requires a valid key (owner decision, 2026-12-12).**
  Missing, wrong, unavailable or incompatible keys fail closed, with no plaintext fallback.
  - **What counts as confidential production.** No setting names a deployment profile today; the
    settings have `API_AUTH_MODE` (`local` or `oidc`) and `LOCAL_ONLY_MODE`. Until DEP-1 (#159)
    defines an explicit profile, `API_AUTH_MODE=oidc` is treated as confidential production: it is
    the only mode that serves users other than the local operator. The owner confirms this proxy,
    or names the setting DEP-1 introduces (section 15).
  - **Local and synthetic use.** `API_AUTH_MODE=local`, offline evaluations, benchmarks and tests
    may run unkeyed, as existing policy allows. Tests run keyed and unkeyed by parameter.
  - **Enforcement, three layers:**
    1. **Settings, at startup** (`config/settings.py`, SEC-2 S2). In confidential production, a
       missing or invalid `APP_ENCRYPTION_KEY` fails startup with a message naming the variable,
       never a value. The key is already validated there as exactly 32 bytes of hex. This refuses
       the whole API, so it also covers `app.db` and `content.db`. That is a product-wide change,
       and the owner confirms it before SEC-2 S2 lands.
    2. **The store selector** (SEC-2 S2) passes `encryption_required`. Without a key,
       `SqliteDocumentStore` refuses to construct (`index_key_required`) and creates no file.
    3. **The file itself.** A keyed open of a plaintext file and an unkeyed open of an encrypted
       file both fail (section 9.5). An index written before a key was added, or after the key was
       removed, therefore fails closed as `index_key_mismatch`; it is never served or rewritten.
  - **Configuration drift detection:**
    - at startup, layer 1 refuses a drifted configuration;
    - at open, layer 3 refuses a drifted file;
    - at runtime, the existing `service.started` telemetry already reports `sqlite_encrypted`
      (`apps/api/main.py`), and SEC-2 S2 adds a `document_index_encrypted` boolean to the same
      allowlisted event;
    - before any public deployment, DEP-1 verifies the production configuration: key present, both
      booleans `true`, and a canary scan of a freshly created index. SEC-2 does not deploy anything.
  - **Key handling is unchanged.** The key is read once by settings and held as bytes. It is passed
    to `encrypted_sqlite.connect` and never appears in logs, telemetry, audit, error messages or
    `repr`. SEC-2 adds no KDF, rotation tool or new secret store. Rotation means re-upload, or a
    later decision.
- **Verification kept in scope** (SEC-2 S1, and again in SEC-2 S4 on the default path):
  - encryption of the main file;
  - `-wal`, `-shm` and rollback journal canary scans;
  - temporary files: `temp_store` is not `FILE`, plus a scan of `SQLITE_TMPDIR` during a large
    replacement;
  - wrong, missing and incompatible key;
  - backup and restore: a keyed copy restores with the same key and fails closed with another;
  - restart;
  - corruption: flipped page, truncation, bad BLOB;
  - vectors **and** metadata both absent from the plaintext scans;
  - key handling: canary key bytes absent from logs, telemetry and exception text.
- **ADR 0021 disposition.** The waiver stays in force until SEC-2 S4 has shipped and its encryption tests
  pass; then ADR 0021 is marked Superseded by ADR 0027 and the documents in its revisit list are
  updated. ADR 0021 is not edited before then. If SEC-2 S4 cannot land before 2027-01-31, the owner
  decides on an extension; this contract neither extends nor retires the waiver.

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

- **Status of these figures (owner-accepted interpretation, 2026-12-12).** They are prototype
  measurements on one machine, not production claims. Release notes, documentation and pull
  requests may quote them only as S0 prototype figures. Product claims wait for the repository
  procedure in section 10.
- **Why hybrid gains least.** It is dominated by the unchanged in-process BM25 stage.
- **Conclusion.** "25 times faster" is **not supported** and must never be used.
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
- **Preserved.** The prototype, benchmark and probe scripts and their raw JSON results are in
  [`evidence/local-exact-document-index-s0/`](evidence/local-exact-document-index-s0/README.md),
  with the commands used. They are not rerun unless a discrepancy needs resolving. Since
  2026-12-11 there have been two additions, both on 2026-12-12:
  - the tolerance check in section 7;
  - a rerun of the SQLCipher probe alone, because its saved record was unusable. Its results match
    section 9.5.

## 10. Performance acceptance thresholds (fixed before implementation)

These thresholds are fixed now, before S1 exists, and are judged in S1 and again in S3.

- **Workload.** The section 9 workloads, rebuilt as a committed benchmark case in S3.
- **Machine.** The same reference machine, or a re-measured Chroma baseline on whatever machine
  is used. *Superseded prospectively for P1–P8, P10 and P13 by amendment A1 (section 15,
  decision 11, 2026-12-15): Linux is the binding production performance platform; Windows figures
  are development-platform evidence. P9, P11 and P12 stay binding on Windows and Linux (A1-M).*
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
| P11 | Cache ceiling (C1) | Accounted bytes never exceed `DOCUMENT_INDEX_CACHE_MAX_MB` (a test, not a benchmark) | not built |
| P12 | Many open indexes (C2) | Peak working-set increase at 1, 8 and 32 maximum-size indexes ≤ the configured ceiling + the single-index P9 figure | not built |
| P13 | Concurrency with replacement (C4–C6) | No errors; no mixed-generation or uncommitted-generation result; query p95 ≤ 25 ms outside the replacement's own lock wait | not built |

- **Cache.** P1 to P4 assume the in-memory cache of section 5.1. Without it, every query pays
  the uncached read (61 / 177 ms), which fails P1 to P3. The cache is therefore a requirement, not
  an optimisation. Eviction churn (C3) is reported, not gated: by design, a churned call costs
  about the uncached figure.

**Repository benchmark procedure (built in SEC-2 S3, required before the SEC-2 S4 cutover).**

- **Command.** A new `document_index` group in the existing runner:
  `python -m scripts.run_benchmarks --only document_index`. It produces the existing report format,
  and its results table goes into `docs/operations/benchmarks.md`. It replaces the prototype
  scripts as the reproduction path, and it is never a CI gate.
- **Cases.**
  - Parameters: backend (`chroma` until SEC-2 S5, `sqlite`, `sqlite` keyed); 384-d and 1,024-d;
    169, 1,693 and 5,000 chunks.
  - Boundaries: every section 9.2 boundary.
  - The cache cases C2–C4.
  - Every report records machine, OS, CPU, Python, NumPy, SQLite and SQLCipher versions, and the
    seed.
- **Coverage required before any performance statement in a release:**
  - **Platforms:** Windows and Linux. Under A1 (section 15, decision 11) both are still measured
    and reported; Linux is binding for P1–P8, P10 and P13, both are binding for P9, P11 and P12.
  - **Python versions:** 3.12 (the images) and 3.14.
  - **Persistence:** keyed and unkeyed.
  - **Realistic workload:**
    - the real `all-MiniLM-L6-v2` embedder over the committed evaluation PDFs;
    - synthetic text at the 5,000-chunk maximum.

    The model runs locally; it may need a one-time model download, but it makes no paid call.
  - **Concurrency:** 8 threads, and 2 processes on one host.
- **Linux figures.** This machine has no local Docker, so the owner chooses where the Linux figures
  come from (section 15). The options are:
  - the existing CI `benchmarks` job (`ubuntu-latest`, Python 3.12, `continue-on-error`,
    indicative only on shared runners), which runs the whole benchmark runner and so picks up the
    new group;
  - a manually dispatched workflow;
  - another Linux machine.
- **Claims.** Speed-ups are quoted only at matched boundaries, from this procedure, with the table
  they come from. The S0 prototype figures (store query about 8.7×, dense about 8×, hybrid about
  1.45×) stay labelled as prototype figures. "25×" is never used.
- **FAISS fallback trigger.** If P1 to P4 or P8 fail at the supported maximum after the design's own
  measures (cache, write-time normalisation), S1 or S3 stops. The FAISS in-memory fallback then goes
  to the owner with the failing figures.
- **What does not trigger it.** A failure caused by the integrity check (P5) or by SQLCipher I/O is
  addressed in the store, not by switching to FAISS.
- **Growth beyond the limit.** No threshold assumes `MAX_DOCUMENT_CHUNKS` above 5,000. The exact
  kernel measured 4.4 ms at 50,000 × 384 in the earlier study, which is indicative only. Raising
  the limit is a separate decision with its own measurement.

## 11. Existing Chroma workspaces (cutover)

**Decision (owner-approved 2026-12-12): fail closed, explicit re-upload, no export tool, additive
`requires_reupload` status.** The facts below were checked against the code on 2026-12-11; SEC-2 S4
confirms them again against the code it changes.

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

**Detection (SEC-2 S4).** A collection is legacy when **either**:

- its recorded `index_backend` is `chroma`; or
- the workspace has a `vectorstore/` directory containing `chroma.sqlite3` and no `docindex/` index.

Detection reads names and file existence only. It never imports chromadb or reads the files.

**Behaviour (SEC-2 S4).**

- **API rehydration.** A legacy collection row is **kept**, marked `requires_reupload`, and not
  rehydrated. Today a failed reopen deletes the row with only a warning log (silent loss); SEC-2 S4 removes
  that path for the legacy case.
- **API surface.** The collection resource gains a status. **Owner decision (2026-12-16): exactly
  three values, `ready`, `requires_reupload` and `unavailable`.**
  - `ready`: the index opened under the recorded backend, scope, model and key; questions run.
  - `requires_reupload`: a legacy Chroma collection (the detection rules above). Document questions
    in that workspace return a deterministic refusal with error code
    `legacy_index_requires_reupload` and the message "These documents were indexed by a retired
    search backend. Upload the PDFs again to search them."
  - `unavailable`: a SQLite index that is missing, corrupt, or under a wrong or missing key, or that
    otherwise failed closed on reopen. It is refused with the existing code
    `document_index_unavailable` and never shown the legacy message, because re-uploading does not
    explain a key or integrity failure to the operator. The index file is kept unchanged; there is
    no plaintext fallback.
  - In both refusals no model is called and no specialist is dispatched, before any retrieval; the
    response names no path, key, failure category or recorded backend.
  - The OpenAPI compatibility check classifies the change as additive (a response enum widened
    from `ready`). A client that handles the status exhaustively can still break on a value it does
    not know, so every client must treat any value other than `ready` as not searchable. The
    first-party consumers were checked on 2026-12-16: the web documents stage, overview card,
    workbench label, demo guide and SQL-approval error path treat only `ready` as indexed and show
    the server's message for either refusal (regression tests include an unknown future value).
    Streamlit and MCP do not read the API status; the Python API clients (`api_isolation_eval`,
    `live_demo`) do not branch on it.
- **Web UI.** The documents stage shows that message on the collection with the existing upload
  control. No new screen.
- **Streamlit.** If a legacy `vectorstore/` directory exists, it shows the same message and does not
  open it.
- **MCP.** `MCP_VECTORSTORE_DIR` set fails at startup with a message naming the new variable. It
  never starts with document search silently disabled.
- **Never claimed.** No log, API field or audit event says "migrated". The audit vocabulary gains no
  migration event.
- **Consistent across surfaces (approved 2026-12-12).**

  | Surface | Detects legacy state | What the user or operator sees | Model call |
  |---|---|---|---|
  | API | Row recorded as `chroma`, or a legacy directory | Status `requires_reupload`; refusal code `legacy_index_requires_reupload` and the message above | None |
  | API (SQLite failure, not legacy) | Reopen fails closed | Status `unavailable`; refusal code `document_index_unavailable`; never the legacy message | None |
  | Web UI | API status | The same message, with the existing upload control | None |
  | Streamlit | Legacy directory | The same message; the directory is not opened | None |
  | MCP | `MCP_VECTORSTORE_DIR` set | Startup fails with a message naming `MCP_DOCUMENT_INDEX_PATH` | n/a (MCP makes no model calls) |

  "No model call" is shown by tests in which a scripted provider records zero calls. The same holds
  for every `index_*` failure category (section 6): when document evidence is unavailable, no model
  is called.

**Release note (owner-approved wording, 2026-12-12).**

> This release changes the document indexing backend. Existing workspaces using the previous
> document index may require their source documents to be uploaded again. Conversation history and
> unaffected workspace data are preserved. Because original uploaded PDFs are not retained by the
> server, document search cannot be restored for affected workspaces if the original files are no
> longer available.

Checked against the behaviour this contract specifies; SEC-2 S4 re-checks it against the code:

| Sentence | Behaviour it relies on | Holds? |
|---|---|---|
| "changes the document indexing backend" | SEC-2 S4 default `sqlite`; SEC-2 S5 removes Chroma | Yes |
| "may require their source documents to be uploaded again" | Only workspaces with a legacy collection are marked `requires_reupload`; others are unaffected | Yes |
| "Conversation history and unaffected workspace data are preserved" | `app.db`, `content.db`, `metadata.db` and uploads untouched; legacy collection rows kept; nothing deleted at cutover | Yes |
| "original uploaded PDFs are not retained by the server" | PDF payload is held in memory during the request only | Yes (today's code; SEC-2 S4 re-checks) |
| "cannot be restored … if the original files are no longer available" | No export, no migration; the legacy directory is never read by the new code | Yes. A rollback could read the retained directory again, but rollback is not a recovery route for users (below) |

Two gaps for the owner (section 15); the approved wording is not changed:

- **MCP operators** are not covered by "workspaces". **Approved line (owner, 2026-12-13):**
  "MCP operators using an existing Chroma-backed document index must recreate the index from their
  source documents. The previous Chroma index cannot be opened by the replacement backend."
  Checked against MCP today: the MCP server only opens an index the application built (it has no
  indexing tool), so "recreate" means uploading the source PDFs again through the API or Streamlit
  and pointing MCP at the new index file. SEC-2 S2 makes `MCP_VECTORSTORE_DIR` fail startup with a
  message naming `MCP_DOCUMENT_INDEX_PATH`; SEC-2 S4 re-checks the wording against the code.
- **Streamlit** sessions do not survive a restart today, so no Streamlit line is needed.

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
- **Rollback is not permission to bypass the security check.**
  - A revert pull request brings back chromadb and orjson, so the required `security` check fails.
  - Under ruleset 29259389 it cannot merge without a new advisory ignore or the admin bypass. This
    contract permits neither, and a rollback does not change that.
  - The supported responses to a defect after cutover are:
    1. **Roll forward** with a fix (preferred).
    2. **Before SEC-2 S5 is merged:** set `DOCUMENT_INDEX_BACKEND=chroma` in SEC-2 S4's own
       release, where Chroma is still installed. This happens inside the stacked series, so it never
       reaches `main` alone.
  - Redeploying an older, already built artifact is outside this contract. It would knowingly
    re-accept the orjson exposure and needs a separate, explicit owner risk decision. Nothing here
    pre-approves it.

## 12. Slices

The slices form one stacked branch series. Each slice is a separately reviewable pull request into
the previous slice's branch. The series reaches `main` in **one** merge at the top, because
`security` is required and strict, and stays red until SEC-2 S5 removes chromadb. No slice is merged
to `main` on its own, and the admin bypass is not used.

### Security integration order and branch strategy (approved in principle, 2026-12-12)

1. **#246** (dependency updates). It contains #244 by ancestry, so #244 is never merged separately.
2. **#248** (hardening H1–H3) is merged, not rebased, into a fresh integration branch on top of
   #246's head (owner decision, 2026-12-13). Its tracing protections land with it.
3. **SEC-2 S1 → S5**, each stacked on the one before. S1 is based on that integration branch,
   which also merges this S0 branch so the accepted contract travels with the code.
4. **One integration pull request** from the SEC-2 S5 head into `main`. This is the only merge of
   the series, and only the owner merges it.
5. **#247** after that merge, rebased onto the new `main`.

```text
main ─┬─ #246 (⊃ #244) ─ #248 ─ SEC-2 S1 ─ S2 ─ S3 ─ S4 ─ S5 ══▶ integration PR → main
      └─ (after merge) #247 rebased on main
```

- Stacking is merge-based (owner decision, 2026-12-13): the integration branch merges #246, #248
  and S0 without rewriting them. Reviewed branch history is never rewritten, no shared branch is
  force-pushed, and review evidence is kept. Later updates to #246 or #248 are merged in, not
  rebased.

**#248 threat-model findings: what becomes obsolete and why.**

- **H1, the Chroma lock-down, becomes obsolete.** H1 protects against environment variables,
  `.env` and secrets files redirecting `chromadb`'s pydantic settings to its HTTP client. That
  client is both the `orjson` path and a network path. H1 also enforces the premise behind the four
  chromadb `pip-audit` ignores: that only the embedded client is used. After SEC-2 S5:
  - chromadb is not installed;
  - those settings, that client and `orjson` no longer exist;
  - the four ignores are removed.

  The threat no longer has a component to act on. The replacement store has no
  environment-driven client configuration and no network code. Its path is derived server-side,
  and it opens local files through stdlib `sqlite3` or `sqlcipher3`. SEC-2 S5 therefore deletes
  H1's code and tests together with chromadb, never before. The threat-model row for the Chroma
  store is replaced by one for the SQLite index:
  - a local file at a server-derived path;
  - SQLCipher when keyed, with the key mandatory in confidential production;
  - MCP read-only;
  - memory not encrypted.
- **Guard against reintroduction.** A test asserts that `chromadb` cannot be imported in the API
  environment, so the obsolete guard is not silently needed again.
- **H2** is H1's tests, and goes with it.
- **H3, the LangSmith and LangChain tracing guard (`config/tracing_guard.py`), stays,** with all its
  tests. It is unrelated to the vector store. The D4 in-process overrides stay recorded as a trust
  boundary; universal prevention is not claimed.
- **#248's documentation changes** to `local-containers.md` and `offline-tooling.md` keep their
  tracing parts. Their Chroma parts are removed in SEC-2 S5.

**What the integration pull request must demonstrate.**

1. **Neither lock contains chromadb or orjson.** `requirements.lock` and
   `requirements-streamlit.lock` both contain neither, shown by a search and by a
   `pip install --dry-run --report` resolution in clean virtual environments: Python 3.12 and 3.14,
   Linux and Windows.
2. **Clean resolution.** `pip check` passes, and a hash-pinned install of each lock succeeds.
3. **All checks green.** Every required check passes on the series head, `security` included. Any
   rerun is stated, with its reason.
4. **No new suppressions.** The diff adds nothing to:
   - the `--ignore-vuln` entries in `.github/workflows/ci.yml`;
   - `.trivyignore`;
   - license-policy exceptions;
   - product-code `noqa` or `type: ignore` comments.

   Only removals appear.
5. **No new vulnerabilities.**
   - `pip-audit --strict` on `requirements.lock` is clean.
   - Trivy on the api and web images is clean.
   - The Streamlit lock's audit result is reported. It stays outside the gate by documented policy;
     its Pillow advisories are tracked separately.
6. **Ignores removed only when the package is absent.** The four chromadb IDs are removed in the
   same commit that removes chromadb from the lock, and a check shows the package is absent from
   both locks.
7. **Requirements preserved.**
   - The only change to `requirements.txt` is the chromadb removal, plus #246's reviewed changes.
   - Every transitive package removed is listed, with the reason (chromadb's own dependency tree).
   - An import smoke test of the API, MCP and Streamlit entry points passes.
8. **Behaviour preserved.**
   - `evals/v1` passes, unchanged or with an owner-approved baseline diff.
   - The OpenAPI check reports only additive changes.
   - The contract and parity suites pass on Windows and Linux.

The integration pull request is not merged by an agent.

Estimates are engineering days for implementation and local verification. CI and review rounds come
on top: allow about one review day per slice.

### SEC-2 S0: architecture and contract (this document)

- **Scope:** ADR 0027 (Proposed), this contract, the reproduced benchmark and its preserved
  evidence, the tracking issue.
- **Files:** `docs/adr/0027-…`, this file, `evidence/local-exact-document-index-s0/`, index rows.
- **Acceptance:** owner approval of the ADR and of the decisions in section 15.
- **Effort:** done (about 1.5 days including revision 2).
- **Rollback:** discard the branch.

### SEC-2 S1: the store and the vector cache

- **Scope:**
  - `src/documents/sqlite_index.py` (`SqliteDocumentStore` and `VectorCache`), implementing
    sections 2–6 and 8, the cache of section 5.1, retirement and `index_id`.
  - A backend-neutral `src/documents/index_types.py` (`RetrievedChunk`, `metadata_matches`,
    `page_span`, `IndexGenerationChanged`), re-exported from the old module so nothing else
    changes yet.
- **Interfaces:** the existing `DocumentIndex` port, the extra methods in section 1, and the new
  `current_generation()` / `expected_generation=`. No caller changes yet.
- **Depends on:** formal S0 approval (granted 2026-12-13), and the merge-based integration branch
  (#246 + #248 + S0; section 12, integration order).
- **Acceptance:**
  - R10: the contract test passes unchanged, with `sqlite` and `sqlite-keyed` added to its
    parameters.
  - R1–R3 unit tests against the float64 reference; the store-level deterministic cases of
    section 7.
  - Section 8: encryption tests, `MemoryError` classification tests, canary scans of the main
    file, `-wal`, `-shm`, journal and temporary files; key-handling canaries.
  - Corruption tests: a flipped page, a truncated file, a bad BLOB length, a NaN vector, a wrong
    `format_version`, `scope`, model or dimensions; each fails closed.
  - Cache tests: C1 (ceiling), isolation, invalidation table, conditional insert, `COMMIT`
    fault, retirement in-process and from a second process, recreated file.
  - Lock-registry and live-reader tests.
  - The S1 benchmark run against section 10, including C2–C4 (P11–P13).
- **Negative controls:** the section 7 items that apply to the store; each mutation is shown to
  fail a named test.
- **Effort:** 3.5–4.5 days (was 2.5–3; the cache, retirement and exception classification add
  about 1–1.5).
- **Review checkpoint:** section 16 (inspectable evidence, a separate technical review pass,
  owner decision on proceeding).
- **Rollback:** the module is unused by callers; delete it.
- **Implementation record (2026-12-13).** Details the contract left open, resolved within it:
  - **Kernel.** Distances use `numpy.einsum("ij,j->i")`, not BLAS `matmul`. Measured: `matmul`
    gives different float32 results for the same row depending on the block it is scored in,
    which would break bitwise agreement between the cached and streamed paths; `einsum` does not
    (mutation M15 shows a test catches the switch). Cost: about 0.6 ms at 5,000 × 384 and 2 ms at
    5,000 × 1,024 on the reference machine, inside P1.
  - **Construction.** `SqliteDocumentStore(index_path, embedder, *, scope, embedding_model,
    encryption_key=None, encryption_required=False, read_only=False, cache=None)`. The embedding
    model identity is explicit; dimensions are recorded by the first non-empty replacement and
    fixed after that. `retire()` is the retirement operation of section 5.1, item 9.
  - **Opening an existing retired file** fails as `index_retired`. A new upload to that path
    therefore needs the file removed first; SEC-2 S4 removes it after retirement.
  - **Keyed page-1 corruption** is indistinguishable from a wrong key in SQLCipher (both fail the
    page-1 HMAC), so it is reported as `index_key_mismatch`. Either way nothing is served,
    written or deleted. Likewise, an unkeyed open of a file whose header is not the SQLite magic
    (an encrypted file, or any non-SQLite or header-damaged file) is `index_key_mismatch`: the
    two cannot be told apart without a key.
  - **Interrupted first open.** `PRAGMA journal_mode = WAL` writes page 1 before the schema
    commits. A writable open that finds such a file (`user_version` 0, empty `sqlite_master`)
    finishes the initialisation under the write lock, so a crash in that window does not leave a
    permanently unreadable file. A read-only open of it fails as `index_unreadable`.
  - **File-system errors** before connecting (stat, header read, directory creation) fail as
    `index_unreadable`, with the original chained; no message carries the path.
  - **Transient SQLite errors** (`BUSY`, `LOCKED`, `NOMEM`, `IOERR`, `FULL`) map to
    `index_resource_exhausted`; other `DatabaseError`s map to `index_unreadable`.
  - **`MemoryError` probe.** After a `MemoryError` from a SQLCipher statement on a keyed
    connection, a fresh connection runs `PRAGMA cipher_integrity_check`: every page failing (or
    "not a database") means `index_key_mismatch`; some pages failing means `index_unreadable`; a
    clean result re-raises the original `MemoryError`. The probe opens with `mode=ro` for a
    read-only store and `mode=rw` otherwise, so it never creates a file or runs recovery for a
    read-only store. It cannot decide, and also re-raises, when it runs out of memory itself,
    meets a transient condition or cannot stat the file. A `MemoryError` from NumPy, JSON or
    cache work inside a scan never reaches the probe: the scan maps it to
    `index_resource_exhausted`, as do the cached and streamed paths for any unclassified one.
  - **Rows beyond the header.** A scan fails as `index_unreadable` as soon as it meets more rows
    than `chunk_count` records, before any of them is used.
  - **A failed rollback** (after a failed write or an unknown commit outcome) discards the
    store's connection, so it never keeps the file's write lock; that store then fails every call
    as `index_unreadable` until it is reopened.
  - **Closed and retired stores** fail every call, including one that would otherwise answer an
    empty question with `[]`. `retire()` on a closed store raises `RuntimeError`; on an already
    retired one it does nothing.
  - **Read-only open** (`read_only=True`, `mode=ro` URI) is implemented and tested in S1 so S2 can
    use it for MCP; writes raise `PermissionError`.
  - **Loader checks** add two to section 5.1, item 8: `metadata.filename` must equal the
    `filename` column, and every stored vector must be unit length (±1e-3) or zero. The content
    digest is verified on every open and every cache load, not only at rehydration.
  - **Telemetry.** `VectorCache.stats()` returns the item 13 counters, gauges and the last
    `load_ms` (plus `peak_bytes`) and nothing else. The `integrity` invalidation reason exists in
    the enum but S1 never emits it: integrity failures are found on load, before anything is
    cached (item 7). Emitting them through the allowlisted telemetry, with its
    allowlist and tests, is SEC-2 S2 (`packages/observability/`).
  - **Shared helper change.** `src/storage/encrypted_sqlite.connect` gains a
    `check_same_thread` pass-through (default unchanged), because one store connection serves
    request threads under the per-file lock.
  - **Lexical index.** As with Chroma today, each store object keeps its BM25 index and the chunk
    text it needs in memory, keyed by `index_id` and generation. That memory is outside the vector
    cache ceiling, as it is outside any ceiling today.
  - Evidence: [`evidence/local-exact-document-index-s1/`](evidence/local-exact-document-index-s1/README.md).

### SEC-2 S2: callers, configuration and key enforcement

- **Scope:**
  - `DOCUMENT_INDEX_BACKEND` gains `sqlite`, which stays non-default until SEC-2 S4.
  - The six direct constructions go through one selector, which passes `encryption_required`.
  - `RetrievalFilter.chroma_where` becomes `index_where`.
  - `DocumentRetriever` gains the generation check of section 5.1, item 9 (no ranking change).
  - `CHROMA_PERSIST_DIR` becomes `DOCUMENT_INDEX_DIR`; MCP gets `MCP_DOCUMENT_INDEX_PATH` with a
    read-only open.
  - `DOCUMENT_INDEX_CACHE_MAX_MB` with its validated range.
  - The confidential-production key requirement at startup (section 8, layer 1), after the owner
    confirms its product-wide effect; the `document_index_encrypted` telemetry boolean.
  - The evaluation environment and benchmarks take the backend as a parameter.
- **Files:**
  - `config/settings.py`, `packages/retrieval/service.py`, `apps/api/main.py`,
    `apps/api/rehydration.py`, `apps/api/feature_routes.py`;
  - `apps/mcp/config.py`, `apps/mcp/server.py`;
  - `src/ui/upload_panel.py`, `src/documents/retriever.py`, `packages/connectors/ports.py`;
  - `packages/observability/` allowlist and its tests;
  - `packages/evaluation/environment.py`, `scripts/mcp_tool_eval.py`, `scripts/run_benchmarks.py`;
  - docs and `tests/test_runtime_configuration.py`.
- **Depends on:** SEC-2 S1.
- **Acceptance:**
  - Every caller works on `chroma`, `sqlite` and `pgvector`.
  - An unknown backend value, an out-of-range cache ceiling, and an old variable name each fail
    closed with a message.
  - Confidential production without a valid key fails startup; local mode without a key starts.
  - The MCP read-only open cannot write: a write attempt fails, and so does a hot rollback journal
    or a snapshot that needs recovery or cannot be verified (amended by section 15, decision 12;
    formerly "and so does a hot journal").
  - The hybrid generation check: an injected replacement between the dense and lexical calls
    yields one retry and then no evidence, never a mixed result.
- **Negative controls:** an unknown backend; a path outside the workspace; MCP pointed at a
  directory instead of a file; the startup key check removed (a test fails).
- **Effort:** 1.5–2 days (was 1–1.5).
- **Rollback:** the backend value `chroma` still works.
- **Implementation record (2026-12-13).** Details the contract left open, resolved within it, and
  interpretations the owner should confirm at the S2 checkpoint:
  - **Selector.** `src/documents/index_selection.py`: `open_document_index(backend, ...)` is the
    only construction path for the API (upload and rehydration through
    `packages/retrieval/service.py`), MCP, Streamlit, the evaluation environment, the benchmarks
    and `scripts/mcp_tool_eval.py`. `index_directory(root, backend)` maps `chroma` to
    `vectorstore/` and `sqlite` to `docindex/` (file `index.sqlite3`); the two never overlap, and a
    resolved path that is not the expected direct child of the workspace (for example through a
    symlink) is refused. An unknown backend raises; `sqlite` without a scope raises. The
    rehydrator opens the backend recorded on the collection row, so an index is never read as
    another backend's.
  - **Key enforcement (section 8).** Layer 1: `Settings.validate_encryption_configuration()`
    runs in `get_settings()` and again in `create_app()`. `API_AUTH_MODE=oidc` is the
    confidential-production proxy and requires a 32-byte `APP_ENCRYPTION_KEY` whatever the
    backend; a malformed key fails without echoing it. Layer 2: the selector passes
    `encryption_required`, so a store refuses to create or open an unkeyed file. Layer 3: the file
    itself (`index_key_mismatch` for a wrong, missing or unexpected key; the file is unchanged).
    Authentication mode and deployment classification stay distinct settings; the proxy is
    interim. **DEP-1 requirement:** the production profile must declare deployment classification
    explicitly and make the key requirement follow it rather than `API_AUTH_MODE`. ADR 0021 is
    neither extended nor retired. The Chroma backend is not refused under OIDC: the ADR 0021
    waiver covers it until S4 (owner to confirm).
  - **Renamed variables (interpretation).** `CHROMA_PERSIST_DIR` and `MCP_VECTORSTORE_DIR` fail
    closed, with a message naming the replacement, when the backend is `sqlite`. With `chroma`
    they keep working until S5, because the existing Chroma configuration must stay compatible;
    section 11 says S2 makes `MCP_VECTORSTORE_DIR` fail outright. Owner to confirm.
  - **MCP.** New `MCP_DOCUMENT_INDEX_WORKSPACE` (`ws_<32 hex>`) binds the read-only open to scope
    `<MCP tenant>/<workspace>`, so another tenant's file fails as `index_scope_mismatch`. MCP
    opens with `mode=ro`: writes raise `PermissionError`, and the file bytes are unchanged.
  - **Hot journal (discrepancy, not changed).** In WAL mode a `mode=ro` open of a crash image
    succeeds, reads only committed frames, and creates the `-shm` file. It does not "fail while a
    hot journal exists" as the S2 acceptance line says; no uncommitted data is ever served. The
    acceptance line needs restating for WAL, or a stricter check; owner to decide.
  - **Generation consistency.** `DocumentRetriever.retrieve()` reads `current_generation()` once
    and passes it as `expected_generation` to the dense query and the lexical search. On
    `IndexGenerationChanged`, or a final generation check that differs, it retries once; a second
    conflict returns no evidence with `generation_conflict=True`, and the RAG agent refuses before
    any model call. Backends without generations (Chroma, pgvector) are unchanged.
  - **Failure mapping.** `DocumentIndexError` reaches the API as `document_index_unavailable`
    (503 for `index_resource_exhausted`, 422 otherwise) on upload, and as a fixed-text
    `RAGAgentError` on questions; both map to the `retrieval_or_grounding` error category. No
    message carries a path, filename or key.
  - **Lifecycle.** Workspace deletion retires the index (cache entries dropped and the identity
    barred), then removes the directory. Collection deletion keeps today's reset, because a
    retired file blocks re-upload to the same path until S4 removes retired files. Streamlit's
    reset retires the session's index; its periodic expiry cleanup removes other sessions'
    directories without retiring them in this process (Streamlit is developer-only; recorded
    limitation).
  - **Telemetry.** Allowlisted, content-free: `document_index_backend`, `document_index_encrypted`,
    `document_index_failure` (category token), `retrieval_generation_retries`,
    `retrieval_generation_conflict` on request spans. The vector cache counters and gauges
    (including one series per invalidation reason) are `bi_document_index_cache_*` service-level
    metrics, registered only with the `sqlite` backend and only when `METRICS_ENABLED`; MCP and
    Streamlit expose no metrics endpoint. `peak_bytes` is not exported. Nothing identifies a
    workspace, file or path.
  - **Evaluation and benchmarks.** `run_evaluations --index-backend sqlite` and `run_benchmarks
    --index-backend sqlite` are report-only; `--update-baseline` is refused for any backend but
    `chroma`, so the frozen baseline cannot be rewritten from the new backend.
  - **Bounded profiling (owner brief B1) and two narrow optimisations (B2).** Windows,
    Python 3.14, synthetic data, indicative only; S3 re-measures on Windows and Linux.
    Harness and raw figures:
    [`evidence/local-exact-document-index-s2/`](evidence/local-exact-document-index-s2/README.md).
    - *P12 (C2, 32 × 384-d) attributed.*
      - Accounted cache: 236.2 MB.
      - Python and NumPy allocations (tracemalloc): 236.6 MB current, 240.3 MB peak.
      - Allocator retention: none after GC.
      - SQLite native page cache: about 2.5 MB per open connection. The open-time integrity scan
        fills SQLite's default 2 MiB page cache, and that memory sits outside the vector cache
        ceiling.
      - Fix: each store connection sets `PRAGMA cache_size = -256` (KiB). Ranking reads the
        vector cache, so warm queries and cache loads do not change. Keyed replacement is about
        7–12% slower at 384-d.
      - With the fix, on the S1 benchmark method, P12 passes:
        - 254.6 MB at 32 × 384-d against the 294.4 MB bound;
        - 278.7 MB at 32 × 1,024-d against 355.5 MB.

        P9 and P5 still pass; keyed P5 at 1,024-d is 922.9 ms against 1,000 ms.
    - *P13 (C4) attributed; not fixed.*
      - The global cache lock is not a factor: acquisition wait p95 0.00 ms (max 0.04 ms) and
        hold max 0.69 ms.
      - SQLite locking on other files is not a factor: a keyed writer alone leaves the other
        indexes at a p95 of 19.9 ms.
      - The failure needs the full C4 pattern. A keyed replacement takes 1.2–1.7 s against a
        0.5 s pause, so index 0's path lock is held about 70% of the time. All 8 query threads
        queue behind it. When it is released, one thread runs the GIL-heavy cache reload while
        the others burst onto unrelated indexes. Result: other-index p95 is about 100 ms keyed
        and 16–59 ms plaintext.
      - `sys.setswitchinterval(0.0005)` alone brings keyed to 16.8 ms. A pure-Python hog of
        matched duration does not reproduce the p95. Together these locate the residual delay in
        GIL scheduling during the post-replacement reload window.
      - The reload is about 75% Python per-row work: digest framing, JSON parse and row checks.
      - So yes, replacement on one workspace delays unrelated workspaces, through the interpreter
        rather than through any lock they share.
    - *Digest framing.* Each row's framed bytes are now hashed in one `update`. The byte stream
      and the digest are identical, pinned by an independent-reference test with its own
      negative control. Cache load is about 7–8% faster. P13 is not materially changed: the
      threshold suite gives 49.3 ms plaintext and 57.2 ms keyed (S1: 139.9 / 174.4), with
      0 errors and 0 mixed results. It is **still a miss**.
    - *Not done (S3 or owner decision):* vectorised row validation; moving per-row work out of
      the interpreter; a process-wide switch interval, which is a deployment knob rather than a
      library change; any change to the C4 cadence. Thresholds are unchanged.
  - Evidence: `tests/test_document_index_selection.py` and `tests/test_document_index_callers.py`.

### SEC-2 S3: parity, quality and benchmark evidence

- **Scope:**
  - Run the section 7 gates on both backends, including the precision safeguard.
  - Add `precision@k` reporting per case and in aggregate.
  - Run `evals/v1` on both backends.
  - Build the repository benchmark procedure (section 10) and run it on Windows and Linux,
    Python 3.12 and 3.14, keyed and unkeyed, with the realistic workload and concurrency.
  - Commit the parity tests, the remaining deterministic cases and all negative controls.
  - Prepare any `evals/v1` baseline change with a per-case diff and reason, for owner approval.
- **Files:** `tests/` (parity, deterministic cases, negative controls),
  `packages/evaluation/retrieval.py` (precision reporting only), `scripts/run_benchmarks.py`
  (`document_index` group), `docs/operations/benchmarks.md` (new table), and possibly
  `evals/v1/baseline.json` (approval required).
- **Depends on:** SEC-2 S2.
- **Acceptance:** R1–R10 and the precision safeguard hold; section 10 thresholds hold on every
  covered platform; the `check_all --full` gate is green apart from `security`.
  *As amended by A1 (section 15, decision 11, 2026-12-15, prospective):* R1–R10 and the precision
  safeguard hold on Windows and Linux; P1–P8, P10 and P13 hold on the controlled Linux run; P9,
  P11 and P12 hold on Windows and Linux (A1-M); the `check_all --full` gate is green apart from
  `security`.
- **Negative controls:** section 7, all items.
- **Effort:** 1.5–2 days (was 1–1.5), plus the Linux run wherever the owner decides.
- **Review checkpoint:** **mandatory owner checkpoint** (section 16): the parity report, the
  precision report with every exact correction, the benchmark tables and any baseline change. If
  any performance threshold fails, stop here and bring the FAISS fallback decision to the owner.
  SEC-2 S4 does not start without the owner's recorded approval on the S3 pull request.
- **Rollback:** none needed; nothing user-facing has changed.

### SEC-2 S4: cutover

- **Scope:**
  - Default `DOCUMENT_INDEX_BACKEND=sqlite`.
  - Section 11 detection and behaviour: API status field, refusal, UI message, Streamlit and MCP
    messages, consistent across surfaces, no model call.
  - File deletion on collection delete, after retirement.
  - The release note (section 11), re-checked against the code.
  - Docs: data classification, threat model (Chroma row replaced, memory exposure stated),
    `responsible-ai.md`, operations, release note.
  - ADR 0021 marked Superseded, only once the encryption tests pass on the default path.
- **Files:**
  - `config/settings.py`, `apps/api/repository.py`, `apps/api/models.py`, `apps/api/routes.py` or
    `feature_routes.py`;
  - the generated OpenAPI and `apps/web` documents stage;
  - `src/ui/upload_panel.py`, `apps/mcp/config.py`;
  - `docs/governance/data-classification.md`, `docs/security/threat-model.md`,
    `docs/governance/responsible-ai.md`, `docs/adr/0021-…` (status line only),
    `docs/architecture/definition-of-done.md` (#16 row), operations docs.
- **Depends on:** SEC-2 S3 and the owner's recorded approval.
- **Acceptance:**
  - Restart, rehydration, deletion and expiry tests pass on the new default.
  - A legacy collection is never dropped silently, never reported as migrated, and its directory
    is never read.
  - The OpenAPI check reports the change as additive.
  - The web unit and mocked browser tests cover the message; scripted-provider tests show zero
    model calls on every surface.
  - Keyed deployments create encrypted indexes; the canary scan passes; confidential production
    without a key does not start.
- **Negative controls:**
  - a legacy row with a deleted `vectorstore/` directory is still marked legacy;
  - a legacy directory with no row is never opened;
  - a keyed restart with the key removed fails closed and keeps the file.
- **Effort:** 1.5–2 days, including the small web change.
- **Rollback:** set `DOCUMENT_INDEX_BACKEND=chroma` (still installed at this point; section 11).

### SEC-2 S5: dependency removal and integration

- **Scope:**
  - Remove chromadb from `requirements.txt` and both locks; delete `src/documents/vector_store.py`
    and the Chroma test parameters.
  - Remove the four chromadb `--ignore-vuln` entries and the Chroma-only environment settings.
  - Remove #248's H1 code and tests (obsolete, section 12); keep H3 and its tests; add the
    "chromadb is not importable" test.
  - `chroma` as a backend value fails closed with a message.
  - Open the integration pull request with the demonstrations listed in section 12.
- **Files:**
  - `requirements*.txt`, `requirements.lock`, `requirements-streamlit.lock`;
  - `.github/workflows/ci.yml` (ignores only), `Dockerfile.api`, `Dockerfile.streamlit`,
    `compose.yaml`;
  - `src/documents/vector_store.py` (deleted), the H1 module and tests, other tests and docs.
- **Depends on:** SEC-2 S4.
- **Acceptance:** section 13 checks and the section 12 integration demonstrations pass, and every
  required check is green on the series head.
- **Negative controls:** `pip-audit` on the pre-S5 lock still fails on orjson, which shows the green
  result is earned.
- **Effort:** 1–1.5 days (was 0.5–1; the rebases and the demonstrations).
- **Rollback:** before merge, drop the slice; after merge, section 11 (rollback consequences).
- **Implementation record (2026-12-16, local, not yet pushed or merged):**
  - Removed: `src/documents/vector_store.py`, #248's H1 test, the `chroma` backend value and the
    `chroma_persist_dir`, `vectorstore_dir` and `collection_name` settings. `chroma`,
    `CHROMA_PERSIST_DIR`, `MCP_VECTORSTORE_DIR` and `MCP_COLLECTION_NAME` fail closed with a
    message naming the replacement.
  - Kept: legacy detection by name only, the exact re-upload message, the three statuses, H3, and
    the historical S0 to S3 evidence (whose scripts need a checkout before S5).
  - Locks: exactly 25 pins leave each lock (chromadb, orjson and 23 others that only chromadb
    required); no other pin changed. The four chromadb `--ignore-vuln` entries are removed with no
    replacement.
  - Legacy plaintext Chroma directories are not migrated, encrypted or deleted by S5; they leave
    through re-upload, deletion or expiry (ADR 0021). Removing the backend prevents new plaintext
    Chroma writes; it does not encrypt historical data.
  - Verification results are in the S5 checkpoint and the integration pull request.

**Total:** about 9–12 engineering days plus review (was 7–9.5; 6–8 before S0). The increase is
the vector cache and retirement design, the exception classification, the startup key check, the
precision safeguard and deterministic cases, and the multi-platform benchmark procedure. With about
one review day per slice and the mandatory S3 checkpoint, about three calendar weeks is realistic
from formal S0 approval; less only if reviews are prompt and the Linux benchmark source is decided
early.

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

## 15. Owner decisions

**Decided at the S0 review (2026-12-12), recorded here:**

- **Benchmark interpretation.** Store query about 8.7×, dense about 8×, hybrid about 1.45×, as
  prototype figures only. Never 25×.
- **Legacy workspaces.** Fail closed; the additive `requires_reupload` status; no export tool; the
  release-note wording in section 11.
- **Encryption.** A valid key is mandatory for confidential production persistence. Local and
  synthetic use may stay unkeyed. ADR 0021 is unchanged until SEC-2 S4.
- **Integration order.** #246 (with #244), #248, SEC-2 S1–S5, then #247. Approved in principle.
- **Vector cache.** Required, with the design added before SEC-2 S1. Not PERF-1.

**Formal acceptance and decisions 2–10 (owner, 2026-12-13).** ADR 0027 and this contract
(revision 2, `09caf39`) are accepted. Acceptance authorizes staged implementation; it is not a
claim that the design is implemented, verified or approved for production. The S1 review checkpoint
and the mandatory S3 owner checkpoint stay.

1. **Formal approval.** Granted. ADR 0027 is Accepted.
2. **Performance thresholds P1–P13.** Approved as written. Relative Chroma comparisons (P3, P4, P8,
   P9) use equivalent workloads, execution boundaries, hardware and software; a Windows laptop
   figure is never compared with a Linux CI figure as if equivalent. Absolute thresholds stay. If CI
   variability makes a measurement inconclusive, it is reported and reproduced under controlled
   conditions, never relaxed silently. Measurements never replace deterministic correctness and
   security tests. No new mandatory CI performance gate without approval.
3. **Parity rules.** τ = 1e-6 absolute on cosine distance, the 2τ near-tie rule, the independent
   float64 reference, insertion-position tie-breaking, the precision safeguard, R1–R10 and the
   deterministic cases and negative controls are approved. Every precision loss attributed to an
   exact correction or a near tie needs per-case evidence. The exception is never automatic
   approval of a retrieval-quality regression. Frozen evaluation baselines stay.
4. **Cache ceiling.** Default 256 MB, range 32–4,096 MB, bounded LRU eviction, exact identity and
   generation matching, SQLite as source of truth, and the invalidation and publication rules are
   approved. The ceiling covers accounted cache allocations, not total process memory (section
   5.1, item 4). Eviction never counts as releasing memory an in-flight reader still holds. The
   uncached path must not grow memory without bound under concurrent requests (section 5.1, item
   6). Existing resource and concurrency controls are reused. DEP-1 validates the ceiling against
   the deployment memory budget.
5. **Confidential-production signal.** `API_AUTH_MODE=oidc` is approved as the interim signal, and
   API startup may refuse to run in that mode without a valid key. The three layers (startup
   settings, store selection, file format and key validation) stay; there is never a silent
   plaintext fallback. OIDC is an interim proxy, not a permanent classification: DEP-1 establishes
   and verifies an explicit production configuration requirement before public deployment, and
   choosing local authentication must not let confidential production run unencrypted. The narrow
   SQLCipher exception classification and its preserved diagnostics stay.
6. **MCP release note.** Approved line in section 11, checked against MCP's behaviour. The
   workspace release note stays as approved.
7. **Linux benchmarks.** Use the existing CI `benchmarks` job where suitable; no new infrastructure
   and no change to required ruleset contexts. If it cannot give comparable or controlled
   measurements, the limitation and a minimal alternative go back to the owner.
8. **ADR 0021.** Unchanged until implementation and verification show the replacement meets the
   encryption requirements. The waiver is retired only after SEC-2 S4 verification and owner
   review, and never extended automatically.
9. **Review ownership.** The owner keeps formal approval. At S1 and S3: inspectable diffs,
   deterministic test results, negative-control evidence, a separate technical review pass, AI
   review distinguished from independent human review, and incomplete verification and residual
   risks reported. The two EVAL-2 S2b human reviewers are a separate requirement.
10. **Residual deletion window.** Conditionally accepted. Evidence already sent to an approved model
    provider cannot be recalled by deleting the local index. Conditions: existing authorization,
    consent, deletion and expiry checks stay effective; a revocation detected before evidence is
    sent fails closed; a retired index serves no later retrieval; cached vectors never bypass
    execution-boundary controls; no new avoidable disclosure window. The boundary at which
    evidence becomes external is documented in SEC-2 S2, where the retriever's final generation
    check is placed. Any existing limitation that needs a separate decision is reported, not
    redesigned under SEC-2.

11. **Production platform and performance amendment A1 / A1-M (owner, 2026-12-15).** A prospective
    change in supported production requirements, not a retrospective passing result. It does not
    accept S3.
    - **Production deployment contract.** Linux containers (the Debian-based images built from
      `Dockerfile.api`, `Dockerfile.web` and `Dockerfile.streamlit`) are the only supported
      production deployment environment. Windows and Linux stay supported development
      environments; Docker Desktop on Windows or macOS runs the same Linux images. Hosting provider,
      production hardware, provisioning and spend are separate deployment decisions (DEP-1); nothing
      here selects or validates production hardware.
    - **A1, binding platform.** Linux is the binding production performance platform for P1–P8,
      P10 and P13, with every threshold in section 10 unchanged. Acceptance needs a controlled Linux
      run: four rounds in rotated case order, each case a fresh process, the section 9 workloads,
      seed, cadence and measurement windows unchanged, on a runner with no other job, with the
      runner's CPU, memory, kernel and contention evidence (load and CPU steal before and after)
      recorded. Every valid and invalid measurement, every configuration median and each acceptance
      outcome is reported. The single-round shared-runner CI `benchmarks` job stays indicative and
      is not sufficient standalone acceptance evidence. If runner variability makes a result
      inconclusive, that is reported, not treated as a pass.
    - **A1-M, memory on every platform.** P9, P11 and P12 stay binding on Windows and Linux. P9 is
      measured on the array-native production paths as well as the original workload; on Linux with
      a resettable peak (VmHWM), on Windows with the PeakWorkingSetSize upper bound. Passing medians
      alone do not establish P9: an individual exceedance blocks acceptance until it is attributed to
      a measurement artefact with reproducible evidence or the memory defect is fixed. No P9 run is
      discarded and no limit is relaxed.
    - **Windows stays mandatory** for functional correctness, R1–R10 including R4, encryption,
      integrity, workspace isolation, lifecycle correctness, compatibility, the existing security
      requirements and the absence of plaintext fallback.
    - **Windows performance visibility and the 20 % regression rule.** Windows P1–P10 and P13 are
      measured with each S3 or release benchmark and published as development-platform evidence,
      never as production performance. The baseline is the committed Windows record
      [`evidence/local-exact-document-index-s3/windows-p13-99800da.md`](evidence/local-exact-document-index-s3/windows-p13-99800da.md):
      per configuration (backend × dimension × production interface `array`, `array-cached`,
      `array-bound`), the median of the four rotated-round other-index p95 values, and for P9 the
      median of three runs. For a candidate measured the same way, regression = (candidate median −
      baseline median) / baseline median; any value above 0.20 is reported to the owner with both
      tables. The baseline changes only by an explicit owner decision recorded with its date, commit
      and the superseded values; a regressed candidate never becomes the baseline by default.
    - **Array-native production workload (formalizes the owner decision of 2026-12-14).** The API,
      MCP and Streamlit write SQLite indexes through `ArrayTextEmbedder` (`array`; the API behind
      `CachingTextEmbedder` with workspace binding, `array-cached` and `array-bound`), so those
      interfaces are the binding production P13 workload. The original `list` workload stays as
      compatibility and regression evidence, reported separately and never merged; it is not a
      binding production latency requirement. `production-list` stays a compatibility diagnostic.
      `embed_texts` stays mandatory, and list functionality, validation, ordering, precision and the
      historical list results are preserved.
    - **History.** Every Windows P13 failure measured before this amendment, including the
      completed 99800da matrix (36 of 56 rounds and 14 of 20 configuration medians above 25 ms),
      and the two Windows P9 exceedances at 99800da stay recorded as failures against the original
      contract. No evidence is deleted or rewritten.

12. **MCP read-only journal amendment I.3 (owner, 2026-12-16).** Conditionally approved. It resolves
    the S2 hot-journal discrepancy recorded in the S2 implementation record, on the evidence in
    [`evidence/local-exact-document-index-s2/mcp-read-only-journals.md`](evidence/local-exact-document-index-s2/mcp-read-only-journals.md)
    and `tests/test_mcp_document_index_journals.py` (#269). The MCP connection rule and the S2
    acceptance line now read:

    > MCP must open the document index with `mode=ro` and serve only a committed snapshot that
    > passes the existing scope, key, generation, integrity and content-digest checks. It must
    > refuse a hot rollback journal and any snapshot that requires durable recovery or cannot be
    > verified. SQLite may create or update the volatile `-shm` WAL index and create an empty
    > `-wal` when absent. An uncommitted WAL tail alone does not require refusal. MCP must never
    > write database pages, append WAL frames, checkpoint, roll back a writer, truncate or delete
    > a journal, or retry with write access. If safe read-only access is unavailable, fail closed.

    Binding conditions (owner). The permitted sidecar activity is SQLite-managed filesystem
    coordination needed for supported read-only access; it is never a modification of application
    data. Preserved without exception: no application content writes; no index generation change;
    no schema migration; no application-initiated checkpoint; no recovery write that modifies
    persisted index contents; no deletion or replacement of index data; no plaintext exposure (the
    `-shm` WAL index carries no page content and the created `-wal` is empty); no change to an
    authorization boundary. MCP fails closed when the committed index state cannot be opened safely
    under these restrictions. A requirement of zero sidecar writes is not adopted. Production MCP
    verification remains a DEP-1 prerequisite: the tests above ran on Windows with the stdlib SQLite
    3.50.4 and SQLCipher 4.12.0 drivers and do not prove every filesystem or SQLite version behaves
    identically.

**Content integrity (owner clarification, 2026-12-13).** The content digest (section 2) covers
security-relevant metadata (filename, page metadata, identity and ordering) as well as text and
vectors, with an unambiguous canonical encoding. It detects corruption. Because it is unkeyed, an
attacker who can rewrite both the data and the digest is not detected; protection against that
comes from SQLCipher's page HMAC on keyed files. No new cryptographic mechanism is added.

**Delivery.** 9–12 engineering days is a planning estimate, not a deadline. Integration order:
#246 (with #244), #248, SEC-2 S1–S5, one reviewed security-green integration pull request, then the
remaining drafts. Stacking uses a fresh integration branch and merges, not history rewrites or
force pushes. Chroma code, tests and advisory ignores are removed only in SEC-2 S5.

## 16. Review ownership and evidence

- **Approval stays with the owner.** No agent approves, merges or marks a checkpoint passed.
- **At SEC-2 S1 and SEC-2 S3**, each pull request carries inspectable evidence:
  - the diff;
  - the exact commands run, with their pass, fail and skip counts;
  - the benchmark JSON and table;
  - a mutation log (each negative control → the test that failed);
  - for S3, the parity and precision report;
  - any known failure, flake or skipped check, stated as such.
- **A separate technical review pass** is run on each of those pull requests:
  - a review by a fresh agent session that did not write the code, with its findings posted to
    the pull request and each one answered;
  - it is labelled **AI review**.
- **Independent human review** is labelled separately, by a reviewer the owner names.
  - AI review never counts as human review or as approval.
  - Where no human reviewer is named, the pull request says so.
- **SEC-2 S3 is a mandatory owner checkpoint.** SEC-2 S4 starts only after the owner's recorded
  approval on the S3 pull request.
- **EVAL-2 S2b human reviewers** (the labelling study) are a separate group and are not drawn on
  for SEC-2 reviews.
