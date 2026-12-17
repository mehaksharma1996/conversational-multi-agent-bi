# ADR 0027: Replace ChromaDB with an exact-search SQLite document index

- Status: Accepted (owner approval on 2026-12-13 of revision 2 at commit `09caf39`, with the
  clarifications under "Owner acceptance" below). Acceptance authorizes staged implementation
  (SEC-2 S1 to S5). It does not mean the design is implemented, verified or approved for
  production deployment.
- Date: 2026-12-11 (revised 2026-12-12, accepted 2026-12-13)
- Issue: [#250](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/250) (security remediation dependency of
  [#243](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/243); part of
  [#131](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/131))
- Related: [ADR 0006](0006-persistence-concurrency-lifecycle.md), [ADR 0016](0016-hybrid-retrieval.md),
  [ADR 0018](0018-pgvector-document-index.md), [ADR 0021](0021-vector-store-encryption-waiver.md),
  [ADR 0022](0022-durable-workspace-metadata.md), [ADR 0023](0023-optional-local-reranker.md)
- Implementation contract: [local exact document index](../architecture/local-exact-document-index.md)

## Context

- `chromadb` 1.5.9 is the default local document index. After
  [#246](https://github.com/mehaksharma1996/conversational-multi-agent-bi/pull/246) it is the only
  package that requires `orjson` in `requirements.lock` and `requirements-streamlit.lock`.
- `orjson` 3.12.0 has unpatched advisories (PYSEC-2026-4403 to -4406). The `security` check is
  required on `main` and fails on every branch while `orjson` is installed. The owner rejected a
  written exception, and chromadb has had no release since 2026-05-05.
- Chroma stores chunk text and embeddings unencrypted. ADR 0021 waives that until 2027-01-31,
  because Chroma opens its own files and the application cannot apply SQLCipher to them.
- The workload is small and bounded. A workspace index holds at most `MAX_DOCUMENT_CHUNKS`
  (default 5,000) chunks of 384 float32 dimensions in production (1,024 in offline evaluations).
  Each upload replaces the whole index. Questions arrive at human pace.
- The `DocumentIndex` port already has two implementations (Chroma, pgvector) and a shared
  behavioural contract test. pgvector needs a server, so it cannot be the only backend
  (offline evaluations, MCP, Streamlit and benchmarks run without one).

## Decision

1. **Primary backend.** Add a third `DocumentIndex` implementation: one SQLite file per workspace
   index holding chunk text, metadata and little-endian float32 embeddings, searched by exact
   cosine distance with NumPy. It uses only packages already locked (`numpy`, stdlib `sqlite3`,
   `sqlcipher3`). It becomes the default and the only local backend. pgvector stays an optional
   backend (ADR 0018).
2. **Retrieval semantics are preserved.** Distance is `1 − cos(q, v)`, as Chroma's cosine space
   reports it. Results are ordered by distance and then by insertion position. Filename filtering
   is applied before ranking. The hybrid retriever, BM25 stage, distance threshold and optional
   reranker are unchanged.
3. **One transaction per replacement.** Vectors, text and metadata change together in one SQLite
   transaction. A failure leaves the previous index readable and unchanged.
4. **Encryption uses the existing path.** When `APP_ENCRYPTION_KEY` is set, the index is opened
   through `src/storage/encrypted_sqlite.connect` (SQLCipher), the same rule that already applies to
   `app.db` and `content.db`. A missing, wrong, unavailable or incompatible key fails closed. The
   code never falls back from an encrypted index to plaintext, and never opens a plaintext index
   while a key is configured. **Confidential production persistence requires a valid key** (owner
   decision, 2026-12-12). Local and synthetic use may stay unkeyed where policy allows. The contract
   names the enforcing components and how configuration drift is detected; DEP-1 verifies the
   production configuration before any public deployment.
5. **Existing Chroma indexes are not migrated.** A workspace whose recorded backend is `chroma`, or
   a `vectorstore/` directory from Chroma, is reported as needing a re-upload. Its row is kept and
   marked, not silently dropped. No export tool is built. Nothing is deleted at cutover; legacy
   directories are removed only by the existing workspace deletion, expiry and collection deletion
   paths.
6. **Approximate search is not adopted.** A FAISS in-memory kernel over the same SQLite store is the
   documented fallback. It is implemented only if measurements on the supported workload fail the
   performance thresholds in the contract.
7. **Single process is the supported deployment.** The design is correct under several processes on
   one host (SQLite file locking and a generation check before every query) but is tuned only for
   one API process. Multi-host deployment remains the pgvector path. No distributed component is
   added.
8. **A bounded, process-wide vector cache is part of the design.** Decoded vectors are cached in
   memory under one configurable ceiling, keyed by index identity and generation. They are
   invalidated on replacement, deletion and expiry, and never published for a failed transaction.
   They never fall back to another workspace's data. The cache is derived state; SQLite stays the
   source of truth. It holds no questions or answers and is not the PERF-1 semantic cache, which
   stays parked. Encryption at rest does not extend to process memory.
9. **Delivery.** The work lands in slices SEC-2 S1 to S5 on a stacked branch series, after #246 and
   #248 and before #247. Because `security` is
   required and strict, the series reaches `main` in one merge whose head passes every required
   check, with chromadb and orjson absent from both lockfiles and no new advisory suppressions.

## Owner acceptance (2026-12-13)

The owner approved this ADR and contract revision 2 (commit `09caf39`): SQLite + NumPy exact
search, the existing SQLCipher integration, transactional vector and metadata persistence, the
bounded process-wide vector cache, preserved retrieval semantics and evaluation baselines, the
fail-closed legacy cutover, eventual removal of ChromaDB and orjson, and FAISS as a documented
fallback only. The S1 review checkpoint and the mandatory S3 owner checkpoint stay in place.

Clarifications recorded with the approval (details in contract section 15):

- Relative Chroma comparisons need equivalent workloads, boundaries, hardware and software. Windows
  laptop figures are never compared with Linux CI figures as if equivalent. Thresholds are not
  relaxed silently, and no new mandatory CI performance gate is added without approval.
- Every precision loss attributed to an exact correction or a near tie needs per-case evidence; the
  exception never pre-approves a retrieval-quality regression.
- The cache ceiling bounds accounted cache allocations, not total process memory. Transient query
  allocations, evicted entries still held by readers and the uncached path are accounted for and
  bounded as described in contract section 5.1. DEP-1 validates the ceiling against the deployment
  memory budget.
- `API_AUTH_MODE=oidc` is an interim confidential-production signal only. DEP-1 must establish an
  explicit production configuration requirement before public deployment. Choosing local
  authentication must not become a way to run confidential production unencrypted.
- The content digest detects corruption. It is unkeyed, so it is not authentication against an
  attacker who can rewrite both the data and the digest. No new cryptographic mechanism is added.
- ADR 0021 stays unchanged until SEC-2 S4 verification and owner review. Its waiver is not
  extended automatically.

## Amendment A1 / A1-M (owner, 2026-12-15)

A prospective change in supported production requirements, recorded in contract section 15,
decision 11. It is not a retrospective passing result and does not accept S3.

- Linux containers are the only supported production deployment environment; Windows and Linux stay
  supported development environments. Hosting, hardware and spend remain DEP-1 decisions.
- Linux is the binding performance platform for P1–P8, P10 and P13, with unchanged thresholds and a
  controlled four-round rotated run. The shared-runner CI benchmark stays indicative.
- P9, P11 and P12 stay binding on Windows and Linux. Unexplained individual P9 exceedances block
  acceptance.
- Windows stays mandatory for correctness, R1–R10 (including R4), encryption, integrity, isolation,
  lifecycle, compatibility and security, with no plaintext fallback. Windows performance is
  published as development-platform evidence under a 20 % regression reporting rule.
- The array-native interface (API, MCP, Streamlit) is the binding production P13 workload; the
  original list workload remains compatibility and regression evidence.
- Earlier Windows P13 failures and P9 exceedances stay recorded as failures against the original
  contract.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep Chroma and wait upstream | `security` stays red and blocks every merge; the owner rejected an exception; upstream is inactive. |
| Persisted FAISS index next to SQLite | Two stores to commit consistently; the index file would be plaintext. Exact search already meets the workload. |
| sqlite-vec | Pre-1.0, inactive since 2026-05; extension loading varies by Python build and is unverified inside SQLCipher. |
| USearch / other ANN libraries | A separate unencrypted index file; approximate results the workload does not need. |
| pgvector as the only backend | Requires a server, which breaks offline evaluation, MCP, Streamlit and benchmarks; psycopg licensing is also unresolved (#252). |
| Export tool for Chroma indexes | Needs chromadb installed, which the security gate forbids on `main`; source PDFs can be re-uploaded. |

## Consequences

- chromadb, orjson and their dependency tree leave both lockfiles. The four chromadb
  `--ignore-vuln` entries in CI are removed in the same merge because the package is gone.
- PR #248's H1 (Chroma local-only settings) becomes obsolete when chromadb is removed, because the
  settings and HTTP client it guards no longer exist. Its code and tests are removed in SEC-2 S5,
  not before. Its H3 tracing guard and tests stay.
- Users of an existing Chroma-backed workspace must re-upload their PDFs to search them again.
  Conversations, tables, analyses and reports in that workspace are unaffected. The owner-approved
  release note says so, and states that search cannot be restored without the original files.
- Decrypted vectors are held in process memory while cached, as SQLCipher pages already are for
  other stores. Memory-level controls belong to the deployment (DEP-1).
- Performance claims come only from the repository benchmark procedure in the contract. The S0
  figures are prototype measurements, and "25×" is not supported.
- The ADR 0021 waiver can lapse once the new index is implemented, verified encrypted when keyed,
  and documented. Until then ADR 0021 stays in force unchanged.
- The `evals/v1` retrieval cases and baseline are re-run on the new backend. A baseline changes
  only with documented evidence and owner approval; a regression is fixed, not re-baselined.
- MCP's `MCP_VECTORSTORE_DIR` (a Chroma directory) is replaced by a path to an index file. The old
  variable fails closed with a message rather than being ignored.

## Rollback

- Before the integration merge: nothing reaches `main`; branches are abandoned.
- After it: revert the merge. Indexes built by the new backend are not readable by Chroma, so those
  workspaces need a re-upload under the reverted release, the same policy in reverse. A revert also
  brings back orjson and a red `security` check, so it is an emergency measure only. Rollback is
  not permission to bypass that check: no advisory ignore and no admin bypass. Rolling forward is
  the preferred response.
