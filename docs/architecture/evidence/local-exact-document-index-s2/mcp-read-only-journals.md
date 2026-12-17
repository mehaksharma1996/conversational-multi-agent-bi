# SEC-2 S2 interpretation 5 — MCP and interrupted SQLite writes

> **Status (2026-12-16):** the proposed wording below was conditionally approved by the owner and
> recorded as contract section 15, decision 12, with binding conditions. The record below is
> unchanged.

**Decision pending.** The tested MCP reader served only verified, committed evidence and
preserved every existing recovery input. It did write SQLite coordination files. A strict
zero-filesystem-write requirement therefore remains unmet. This AI review proposes wording for
owner approval and makes no change to the [contract](../../local-exact-document-index.md).

## What ran

Base `b37c57f17589ff1cc2db5ec5c9160519d9019e95`, Windows AMD64, CPython 3.14.3,
stdlib SQLite 3.50.4 and SQLCipher 4.12.0 community (SQLite 3.51.1). The focused suite passed
all ten cases, five per driver. Keys, embeddings and content were synthetic. It used the
real MCP configuration, index open, scope binding, integrity checks and document search.

```powershell
python -m scripts.run_pytest --target tests/test_mcp_document_index_journals.py -v
```

| Fixture | Observed with both drivers |
|---|---|
| Live WAL writer holding a spilled, uncommitted update | The independent MCP reader returned the previous two passages. The transaction remained open until the writer rolled it back. |
| Interrupted WAL writer, no shared-memory file | The main file alone had stale content. Only the committed WAL repair restored the digest. MCP returned exactly the two repaired passages, ignored the later uncommitted spill and created a nonempty `-shm`. |
| Same crash, invalid committed digest | MCP refused the open with `index_unreadable`. SQLite still created `-shm`. |
| Interrupted rollback-mode writer, hot `-journal` header present | MCP refused the open with `index_unreadable`. The hot journal remained intact. |
| Clean WAL database with no sidecars | Opening and closing created a zero-byte `-wal` and a 32,768-byte `-shm`. The main file stayed unchanged. |

The child writer exited without cleanup during a transaction after forcing dirty pages to
disk. The WAL crash cases copied the stopped writer's database and WAL into a fresh directory,
leaving the source files intact. Tests compared file identities, modification times and SHA-256
digests before and after MCP access for the database and existing WAL or rollback journal.
Every attempted MCP store reset raised `PermissionError`.

The tests establish the observed behavior on this Windows stack. They do not prove that
no transient write occurred or that every filesystem and SQLite version behaves identically.
Ordinary shared-memory coordination can include rebuilding the WAL index. Its creation is a
filesystem write even when no durable page or transaction log changes. Do not treat an
unfinished WAL tail as a hot rollback journal or remove sidecars to make a read succeed.

## Proposed replacement for the MCP connection rule and S2 acceptance line

> MCP must open the document index with `mode=ro` and serve only a committed snapshot that
> passes the existing scope, key, generation, integrity and content-digest checks. It must
> refuse a hot rollback journal and any snapshot that requires durable recovery or cannot be
> verified. SQLite may create or update the volatile `-shm` WAL index and create an empty
> `-wal` when absent. An uncommitted WAL tail alone does not require refusal. MCP must never
> write database pages, append WAL frames, checkpoint, roll back a writer, truncate or delete
> a journal, or retry with write access. If safe read-only access is unavailable, fail closed.

If the owner requires zero sidecar writes, retain the current gate. The present implementation
cannot satisfy that rule even on the tested clean checkpoint. A separate implementation must
demonstrate filesystem-enforced read-only access or refusal before opening a writable directory.
