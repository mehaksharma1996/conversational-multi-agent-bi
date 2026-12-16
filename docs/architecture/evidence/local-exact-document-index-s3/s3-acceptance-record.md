# SEC-2 S3 acceptance record

S3 is **accepted** for the production implementation below. Acceptance became effective on
2026-12-16, when the owner's written conditions (2026-12-16, second conditional acceptance) were met.
This record reconciles the production and evidence SHAs. It does not change the evidence; the
measurements are in [s3-acceptance-packet.md](s3-acceptance-packet.md) and the records it links.
This is an AI-produced record of the conditions and their evidence, not a human review.

## 1. Identities

| | |
|---|---|
| Accepted production implementation | `0e6485efbb54697dc53c12a29884d8d6a24d330e` (`sec2/s2-callers-config`, draft PR #260) |
| Document-index implementation | `src/documents` tree `7bb20156ba045d240bd8ef0bbc5931b90dfe0813`, byte-identical at `3079a6e` (the implementation every R1–R10 and P1–P13 measurement covers) and at `0e6485e` |
| Production change after `3079a6e` | `0e6485e` only: one line in `src/orchestration/langgraph_orchestrator.py` (section 3) |
| Final evidence SHA | `0e6485e`: the CI runs in section 2 ran on it. This record is committed after it and is documentation only |
| Superseded proposal | `3079a6e` as the accepted production SHA. It is replaced by `0e6485e`; its evidence still applies through the identical document-index tree |

Commits after `3079a6e`, oldest first: `7aa029c`, `b2aa0cd`, `8941854`, `f8af208` and `c238b26`
(documentation, tests and CI only), `e0e3921` (R6 reference test) and `0e6485e` (section 3).
`config/`, `packages/`, `apps/` and both dependency locks are unchanged from `3079a6e`.

## 2. CI on `0e6485e`

| Run | Event | Result |
|---|---|---|
| CI 49805997651 | pull request | 9 of 10 jobs pass; `security` fails only on orjson PYSEC-2026-4403, -4404, -4405 and -4406 |
| CI 49805987118 | push | same: 9 of 10, `security` fails only on the same four orjson advisories |
| SEC-2 controlled Linux benchmark 49805987421 | push | pass (the `controlled` job succeeded) |

The `security` failure is the documented one that S5 removes. At `e0e3921` the previous runs were
CI 49724213515 (pull request) and 49724205888 (push), each 9 of 10 with the same failure, and the
controlled Linux run 49724205916 passed.

**R6 on Linux.** `tests/test_document_index_r6_threshold.py` ran and passed in `quality
(ubuntu-latest, 3.12)` and `(ubuntu-latest, 3.14)` at both `e0e3921` and `0e6485e`. At `0e6485e`
both jobs report 5,840 passed, 21 skipped and 0 failed. On Windows it passes 4 of 4 locally and in the
CI `quality (windows-latest, …)` jobs. This closes the one pending row of the packet (R6, Linux).
The test file blob `18fb1f45` is identical to the one the packet cites under `5254fa7`.

## 3. Checkpoint serialization correction (`0e6485e`)

- **Defect.** S1 (`282cfe7`) moved `RetrievedChunk` to `src.documents.index_types`. The question
  graph's checkpoint allowlist still named `src.documents.vector_store`, but LangGraph records
  `type.__module__`. It therefore blocked the class ("Blocked deserialization") and restored every
  checkpointed chunk as a `dict`. A hybrid answer resumed after SQL approval came back with dict
  chunks, and `_format_sources` on them raises `AttributeError`. `main` was not affected. No
  user-visible failure was found, because the post-resume nodes read only `.answer`.
- **Change.** The entry now names the defining module. The allowlist keeps three entries; one is
  replaced and none is added. `pickle_fallback` and every other serializer setting are unchanged.
- **Verification.**
  - `tests/test_question_checkpoint_serializer.py`, 4 cases:
    - every allowlisted entry names its class's defining module;
    - a `RAGAnswer` with chunks round-trips with `RetrievedChunk` intact;
    - source formatting after restoration equals formatting before it;
    - no blocked-deserialization log.
  - The same cases on the unfixed allowlist: 2 of 4 fail.
  - **Unsupported types are still refused.** In a probe, a dataclass in the same module that is not on
    the allowlist was restored as a `dict` with the blocked log. The probe is not committed; the
    allowlist test pins the exact entries.
  - **Approval and resume behaviour** is covered by existing tests, all passing in the full suite:
    - the 8 hybrid-approval tests in `tests/test_langgraph_orchestrator.py`;
    - the pending-approval checkpoint golden in `tests/test_orchestrator_characterization.py`;
    - `test_sql_approval_api_is_tenant_scoped_revalidated_and_audited`;
    - `test_a_pending_sql_approval_is_failed_safely_after_a_restart`.
  - **Checkpoint compatibility** is covered by `tests/test_investigation_checkpoint.py`, which
    passes. The investigation serializer is separate and unchanged.
  - The question graph uses `InMemorySaver`, so no persisted checkpoint names the old path.

## 4. Regression and evaluation at `0e6485e`

- **Full suite.** Windows: 5,836 passed, 25 skipped, 0 failed. Linux CI: 5,840 passed, 21 skipped.
  The counts differ through platform skips.
- **Evaluations.** `sqlite` and `chroma` are each 85/85 with 0 critical failures and gates passed.
  The `sqlite` per-case report equals `f2ad102`'s apart from timing fields (0 differences). No
  baseline changed.
- **Ruff, ruff format and mypy** pass, locally and in CI.

## 5. Conditions

| Owner condition | Status |
|---|---|
| Applicable CI passes, only the four orjson advisories failing | Met (section 2) |
| No new correctness, security, memory or performance regression | Met. The one found is corrected in `0e6485e`. Memory and performance paths are unchanged (identical `src/documents`) |
| Document-index implementation identical to the one the R1–R10 and P1–P13 evidence covers | Met (tree `7bb20156`) |
| Checkpoint correction passes its verification | Met (section 3) |
| Production and evidence SHAs reconciled | Met (section 1) |
| Earlier conditions: R6 on Linux, verification controls, R1–R10 and P1–P13 reconciled, limitations visible | Met. Packet sections 2–5, and R6 here |

## 6. Limitations kept visible

They are unchanged from the packet, sections 6–7:
- **Historical Windows P9 spikes.** Two were recorded (121.17 and 120.82 MiB at `99800da`). Their
  cause is not established, and they did not recur in 84 later runs.
- **Windows P13 and P3 at 1,024-d** exceed the original thresholds. They are not binding under A1.
- **NumPy fixture generation is platform-dependent** for rare tail values. The frozen fixture is
  unchanged.
- **Shared CI runners** have host-dependent timings.
- **M7 survives by design.**
- **Deferred maintenance**, kept and outside SEC-2 scope:
  - `_digest_row` is unused by production code;
  - P13 diagnostic stage attribution;
  - the UTC-midnight test defect (#242, draft PR #261).
- **Tuples come back as lists.** msgpack restores tuples, including empty ones, as lists in the
  question checkpoint. This is a separate effect and is not asserted.
