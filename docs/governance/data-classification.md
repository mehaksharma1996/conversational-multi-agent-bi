# Data classification

Four classes cover everything the application stores, logs, or sends. The rules below describe what the
code does today; where a control is missing, the gap is stated rather than implied away. Related:
[responsible AI](responsible-ai.md), [audit and observability](audit-and-observability.md),
[ADR 0007](../adr/0007-observability-privacy.md), [ADR 0021](../adr/0021-vector-store-encryption-waiver.md),
[ADR 0022](../adr/0022-durable-workspace-metadata.md).

## Classes

| Class | What it is | Examples |
|---|---|---|
| **C0 Public** | Safe to publish; no user data | Source code, documentation, OpenAPI contract, synthetic evaluation fixtures |
| **C1 Operational** | Describes the system's behaviour, never user content | Telemetry events, audit events, job records, the metadata database (identifiers, filenames, consent, timestamps, counts) |
| **C2 Confidential** | User-supplied or user-derived content | Uploaded CSV, Excel, and PDF files; parsed tables and their SQLite copies; profiles, analyses, reports; questions, answers, SQL, result rows, exports; document chunks and embeddings |
| **C3 Secret** | Credentials and keys | `GEMINI_API_KEY`, `APP_ENCRYPTION_KEY`, OIDC client secret, Postgres DSN, session cookies |

## Where each class lives and what protects it

| Data | Class | Location | At rest | Retention | Deleted by |
|---|---|---|---|---|---|
| Uploaded files | C2 | `<data>/api/<tenant>/<workspace>/uploads/` | Plain files (host disk encryption) | Workspace lifetime | Workspace delete or expiry |
| Table copy for guarded SQL | C2 | `…/sqlite/app.db` | SQLCipher when `APP_ENCRYPTION_KEY` is set | Workspace lifetime | Workspace delete or expiry |
| Conversations, messages, exports | C2 | `…/content.db` | SQLCipher when `APP_ENCRYPTION_KEY` is set | Workspace lifetime (messages capped by `MAX_CHAT_MESSAGES`) | Workspace delete or expiry |
| Document index (SQLite, default since SEC-2 S4) | C2 | `…/docindex/index.sqlite3` | SQLCipher when `APP_ENCRYPTION_KEY` is set; confidential production does not start without a key | Workspace lifetime | Collection delete (retired, then removed), re-upload, workspace delete or expiry |
| Document index (Chroma, legacy only; the backend was removed in SEC-2 S5) | C2 | `…/vectorstore/` | **Not encrypted** (ADR 0021, expires 2027-01-31) | Kept and never opened until the PDFs are uploaded again | Successful re-upload, collection delete, workspace delete or expiry |
| Document index (pgvector) | C2 | Postgres, scoped by tenant and workspace | Operator's database controls | Workspace lifetime | Workspace delete or expiry (`purge`) |
| Embedding cache | C2 (vectors only, no text) | Process memory | Memory only | Process lifetime, LRU-bounded | Workspace delete or expiry |
| Metadata database | C1 | `<data>/api/.metadata/metadata.db` | Plain SQLite (no content) | Workspace lifetime | Workspace delete or expiry |
| Jobs and rate-limit windows | C1 | Process memory | Memory only | Short TTL | Workspace delete or expiry |
| SQL approval checkpoints | C2 | Process memory | Memory only | Until decided or workspace removal | Workspace delete or expiry |
| Audit log | C1 | `<audit dir>/<tenant>.jsonl` plus sealed `<tenant>.NNNNNN.jsonl` segments | Plain, hash-chained | Rotated at `AUDIT_MAX_SEGMENT_BYTES`; **retained until the operator archives it** with `scripts.audit_maintenance` (nothing is deleted automatically) | Operator, by archiving off-host |
| Telemetry | C1 | Process logs | Container log rotation | Log rotation (10 MB x 3) | Log rotation |
| Secrets | C3 | Environment, never in images, compose files, or logs | Operator's secret handling | Operator's | Operator |

Workspace backups ([guide](../operations/local-containers.md#backup-and-restore-workspace-state)) copy every
C2 location above except process memory, so a backup is C2 and must be protected like the data itself.

## Handling rules

- **Telemetry and audit never carry C2 or C3.** Telemetry attributes are an allowlist
  (`packages/observability/telemetry.py`); audit events are an allowlist of names and attributes
  (`packages/governance`). Adding a field that could hold a question, SQL, rows, document text, a prompt, or
  a secret is forbidden and is guarded by tests.
- **Idempotency keys** are client-supplied and are stored only as SHA-256 digests.
- **Model providers receive a minimised subset of C2** (question, schema, redacted samples and excerpts)
  only after workspace consent, and nothing at all in `LOCAL_ONLY_MODE`
  ([disclosure table](responsible-ai.md#data-sent-to-gemini)). Query result rows are not sent.
- **Logs** never include raw content unless `DEBUG_LOG_RAW_CONTENT` is enabled, which must not be used on
  shared machines.
- **Exports and reports** are C2 and are delivered only to the owning tenant through the API.
- **Tenant isolation:** every lookup is scoped by tenant; a foreign resource returns the same not-found as a
  missing one.

## Known gaps

- The audit log rotates and can be archived by an operator, but there is no automatic age-based retention and no
  built-in off-host copy; an anchor proves where the retained chain starts, not what was archived (tracked in #18).
- The default SQLite document index, `content.db` and `app.db` are encrypted only when a key is configured.
  A legacy Chroma index left by an earlier release stays unencrypted (ADR 0021) until the PDFs are uploaded
  again or the workspace is deleted; nothing opens it, since the Chroma backend was removed (SEC-2 S5). Uploaded files and `metadata.db` are
  plain files.
- Users can see how long data is kept (`retention_hours`, `expires_at`; shown in the UI footer) and download
  everything the workspace holds as one ZIP (`GET /workspaces/{id}/export`, UI button "Export my data"). The
  export is built in memory and capped by `MAX_WORKSPACE_EXPORT_BYTES`; indexed PDFs are not retained, so only
  their names and counts are included. The download is audited as `workspace.exported` without content.
- Redaction is regex-based best effort and does not apply to the typed question.
