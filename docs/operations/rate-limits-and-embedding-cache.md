# Rate limits and embedding cache

The API applies fixed-window limits to tabular uploads, PDF indexing, analyses, messages, starting an
investigation, and deciding an investigation's plan or SQL. Each counter is isolated by tenant,
workspace, and operation. Exceeding a limit returns HTTP 429 using the normal error envelope plus
`Retry-After`. Defaults are intentionally generous for local development.

Cancelling an investigation and reading its status or evidence are not limited: a stop must always be
accepted, and a 429 must not interrupt status polling. Exporting a finished report is not limited
either: it is bounded local rendering that calls no provider and starts no work. An investigation
limit is checked after the tenant check, so a foreign or unknown ID gets the usual 404 and spends
nothing. A replayed create spends the limit, so a retry at the limit sees a 429 instead of the replay.

This state is process-local: replicas do not share quotas, and a restart resets counters. Configure
the window and per-operation counts with `RATE_LIMIT_WINDOW_SECONDS`,
`RATE_LIMIT_TABULAR_UPLOADS`, `RATE_LIMIT_DOCUMENT_INDEXES`, `RATE_LIMIT_ANALYSES`,
`RATE_LIMIT_MESSAGES`, `RATE_LIMIT_INVESTIGATIONS`, and `RATE_LIMIT_INVESTIGATION_DECISIONS`. A
distributed deployment needs a shared limiter before treating these as enforceable service quotas.

Document embeddings use an in-memory LRU bounded by `EMBEDDING_CACHE_MAX_ENTRIES`. The cache stores
numeric vectors only. Its key includes tenant, workspace, embedding-model identity, and a SHA-256
digest of the input text; it never retains source text. Re-uploading unchanged content in the same
workspace/model can avoid recomputation, while changed content/model/scope misses. Workspace deletion
or expiry purges both rate-limit counters and cached vectors. Telemetry reports only hit/miss/entry
counts and limit decisions, never keys, vectors, document text, or other user content.

If the embedding provider raises, returns the wrong number of vectors, or returns a list with
a row that cannot be converted, the call raises and adds no new vectors. Before batching, a
malformed later list row could leave earlier rows cached. A retry now recomputes those misses.
Lookups can still refresh existing entries, and successful earlier provider batches remain
cached. This guarantee covers provider calls and row conversion. Later index validation or
transaction rollback does not undo a successful cache insertion.

Provider-side 429 handling, backoff, and accounting under threads (EVAL-3, #148) are described in
[concurrency and rate limits](concurrency-and-rate-limits.md).
