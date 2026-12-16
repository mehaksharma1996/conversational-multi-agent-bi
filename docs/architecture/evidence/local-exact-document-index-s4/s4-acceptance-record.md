# SEC-2 S4 acceptance record

S4 (the default cutover to the SQLite document index) is **accepted** for the production revision
below. Acceptance became effective on 2026-12-16, when the owner's written conditions of that day
were met. This is an AI-produced record of the conditions and their evidence, not a human review.

## 1. Identities

| | |
|---|---|
| Accepted production revision | `e4259c699f0777909d708c48618e7dc0c3884e18` (`sec2/s2-callers-config`, draft PR #260) |
| Base (S3 acceptance record) | `833071b` (S3 accepted at `0e6485e`) |
| S4 commits, oldest first | `4979ada` (sqlite default), `78d0ff4` (legacy collections kept and refused; status; web stage), `11e4dfd` (directory detection; Streamlit; mocked browser test), `f525f2b` (encrypted index in workspace backup), `aa6917d` (docs), `efae96a` (docs: three statuses, backup quiescence), `5bc8725` (web: only `ready` counts as indexed), `e4259c6` (test formatting) |
| Final evidence SHA | `e4259c6`: the CI runs in section 2 ran on it. This record is committed after it and is documentation only |

Both dependency locks are unchanged by S4. ChromaDB and orjson are still installed; S5 removes them.

## 2. CI on `e4259c6`

| Run | Event | Result |
|---|---|---|
| CI 49867326565 | pull request | 9 of 10 jobs pass; `security` fails only on orjson PYSEC-2026-4403, -4404, -4405 and -4406 |
| CI 49867309057 | push | same: 9 of 10, the same four orjson advisories |
| SEC-2 controlled Linux benchmark 49867308507 | push | pass |

The `quality` jobs pass on Windows and Linux for Python 3.12 and 3.14. `aa6917d` had the same
result (CI 49850376032 and 49850390573; controlled 49850375765).

## 3. Conditions

| Condition | Evidence |
|---|---|
| CI passes, only the four orjson advisories fail | Section 2 |
| Linux and Windows correctness | Section 2; locally `check_all --full` 10/10 at `aa6917d` and at `e4259c6` |
| Three-status contract (`ready`, `requires_reupload`, `unavailable`; owner decision 2026-12-16) and its first-party consumers | Contract section 11. Web: only `ready` counts as indexed in the documents stage, overview card, workbench label and demo guide; an unknown value is shown as unavailable; the SQL-approval path shows that a document-index refusal ran nothing and left the request pending. Four focused tests fail on the pre-fix source and 13/13 pass after it; the web suite is 378/378 |
| Legacy recovery keeps metadata, history, identity and isolation | `tests/test_document_index_cutover.py`, `tests/test_api_recovered_conversations.py` |
| Refusals make zero model calls and dispatch no specialist | Cutover tests with a scripted provider and counting embedder (0 calls) for questions and investigations. The SQL-approval resume uses the same guard before the orchestrator is built; at S4 it is covered by the web refusal test only, and an API-level test is added in S5 |
| Re-upload restores readiness; a failed re-upload keeps the legacy state | Cutover tests |
| Encrypted backup and restore | `tests/test_workspace_backup.py` (keyed index encrypted in archive and after restore; same key ready; other or no key `unavailable` with the file unchanged; corrupt plaintext index detected; legacy index reported and kept in place) |
| Frozen evaluations, no baseline change | sqlite and chroma each pass their gates with 0 per-case differences from `f2ad102`; `evals/` unchanged |
| No new regression | Negative controls: 19 new or rewritten tests fail on the pre-S4 code; the existing backup test caught and stopped one regression during development. Targeted timings: backup integrity check about 4 ms per MiB of plaintext index (156 ms at 40 MiB) with no Python-heap growth; legacy detection about 47 µs per collection row on restart; refusals return before retrieval |
| Streamlit in a lock-consistent environment | Clean virtual environments built from `requirements-streamlit.lock` on Python 3.12.15 and 3.14.3, each matching the lock exactly; the `streamlit-dev` targets pass 25/25 on both |
| S3 evidence reconciled | The document-index store is unchanged by S4; S3's R1–R10 and P1–P13 still cover retrieval. The new recovery and backup paths were measured separately (above) |

Existing tests adapted in S4: the three deletion tests share one helper, which now counts chunks
through the configured backend (their assertions are unchanged: above 0 before deletion, exactly 0
after, and unchanged after another tenant's refused delete); the former silent-drop test now asserts
the approved fail-closed behaviour.

## 4. Restrictions and dispositions carried forward

- **Backup quiescence.** Backups must be taken with the API stopped. A copy taken during writes can
  hold an index that verifies by digest and fails closed as `unavailable` after restore. `restore`
  enforces quiescence; `backup` does not. Backup is not claimed safe during concurrent writes.
  **DEP-1 prerequisite (owner decision 2026-12-16):** before any production deployment, backup must
  enforce quiescence or take a consistent snapshot, so the inconsistent-backup condition cannot
  occur; a warning is not sufficient. Not part of S5.
- **ADR 0021.** Deferred to S5 verification. Under S4 the `chroma` rollback can still write
  plaintext, and legacy plaintext Chroma directories stay on disk until they are re-uploaded or
  their workspaces expire. The waiver is neither extended nor retired.
