# SEC-2 S1 evidence: SQLite exact document index store and vector cache

Evidence for the SEC-2 S1 review checkpoint of
[ADR 0027](../../../adr/0027-local-exact-document-index.md) and its
[contract](../../local-exact-document-index.md). Nothing here is a CI gate. Measurements are
indicative (`docs/operations/benchmarks.md` rules apply) and come from one Windows machine; the
Linux figures come from SEC-2 S3's repository benchmark group (contract section 10).

**After SEC-2 S5.** `bench_s1.py` imports `src.documents.vector_store`, which S5 deleted with
chromadb. Rerun it from a checkout before S5 (for example `37ef209`) with that checkout's lock. The
recorded results are unchanged.

| File | What it is |
|---|---|
| `mutate.py` | Negative-control runner: applies each mutation to a throwaway copy of the tree, runs the named tests, restores the file |
| `mutation_log.json` | Its output on 2026-12-13 |
| `bench_s1.py` | S1 benchmark: `SqliteDocumentStore` (plaintext and keyed) against `ChromaDocumentStore`, same run, same machine |
| `main.json`, `subprocess.json` | Its raw output (warm-path figures; cold-open, memory, many-index, churn and concurrency figures) |

## Negative controls (contract section 7; mutation log)

Command (from a copy of the tree, never the working tree):
`python mutate.py <copy_root> <python> mutation_log.json`. Baseline with no mutation: the targeted
tests pass (42 passed in the first run; 44 in the second, which adds the M19 test).

| ID | Injected defect | Result | Test that fails |
|---|---|---|---|
| M1 | Two results swapped outside a near-tie group | killed | `test_r1_every_query_matches_the_float64_reference` |
| M2 | Ties broken by descending position | killed | `test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position` |
| M3 | Filename filter applied after top-k | killed | `test_filename_filter_is_applied_before_ranking` |
| M4 | Stored vectors not normalised | killed | `test_r1_every_query_matches_the_float64_reference` |
| M5 | Generation dropped from the cache key | killed | `test_second_process_sees_replacement_and_retirement` |
| M5b | `expected_generation` check dropped | killed | `test_every_replacement_advances_the_generation_even_with_identical_content` |
| M6 | Scope check removed (cross-scope open) | killed | `test_scope_swapped_file_fails_closed` |
| M7 | Row-count check removed | **survives** (redundant control; owner-accepted conditionally at the S1 review): the content digest also covers `chunk_count` | — |
| M7b | Row-count check and digest comparison both removed | killed | `test_tampered_or_malformed_files_fail_closed_at_open` (chunk count n+1, and 5 other tamper cases) |
| M7c | Digest comparison removed, row-count check kept | killed | `test_tampered_or_malformed_files_fail_closed_at_open` (5 cases: tampered content, chunk id, filename and metadata, page metadata, swapped positions) |
| M8 | `index_id` dropped from the cache key | killed | `test_recreated_file_never_uses_an_entry_of_the_old_file` |
| M9 | Path entries not dropped when the `COMMIT` outcome is unknown | killed | `test_failed_replacement_…[commit]`, `test_commit_that_succeeds_but_reports_failure_…` |
| M10 | Retirement closes without committing `state = retired` | killed | `test_second_process_sees_replacement_and_retirement` |
| M11 | NumPy `MemoryError` mapped to `index_key_mismatch` | killed | `test_numpy_memory_error_is_a_resource_failure_and_caches_nothing`, `test_memory_errors_from_numpy_or_a_healthy_file_are_resource_failures` |
| M12 | R1 rank rule uses τ instead of 2τ | killed | `test_r1_rank_rule_needs_2tau_not_tau` |
| M13 | Eviction counted as releasing memory a reader still holds | killed | `test_evicted_entry_still_referenced_keeps_counting_until_released` |
| M14 | Unconditional cache insertion after invalidation or retirement | killed | `test_publication_after_invalidation_or_retirement_is_never_resident` |
| M15 | BLAS `matmul` instead of the per-row `einsum` kernel | killed | `test_r2_tie_order_survives_the_streaming_path` |
| M16 | Embedding-model identity check removed | killed | `test_model_identity_mismatch_fails_closed` |
| M17 | Digest omits filename and metadata | killed | `test_tampered_or_malformed_files_fail_closed_at_open` (filename and page-metadata cases) |
| M18 | Keyed open of a plaintext file falls back to plaintext | killed | `test_key_mismatches_fail_closed_and_leave_the_file_untouched[plaintext_under_key]` |
| M19 | Writer loads its uncommitted generation into the cache before `COMMIT` | killed (second run) | `test_a_writer_never_publishes_an_uncommitted_generation[plaintext,keyed]` |

M5 and M15 first **survived** (2026-12-13, first run): the cross-process test compared only the
generation of the returned rows, and the streaming test was too small to expose BLAS block
effects. Both tests were strengthened (the child's ordered result must equal the owner's; every
row is compared at 384 dimensions) and the rerun kills both.

**M19 (S1 review condition A1).** The first run left M19 alive: the failed-replacement test only
observes what is *served*, and the unknown-outcome drop (M9's target) removes the early entry
before anything is served. The contract keeps two separate invariants: (1) an uncommitted
generation is never *published* to the cache; (2) a failed or uncertain commit never leads to one
being *served*. The new test observes invariant 1 directly at the existing publication interface:
a `VectorCache` subclass records, at every `publish`, the generation of the entry and the
generation an independent read-only connection sees as committed at that moment (WAL shows another
connection only committed state). It drives a successful replacement and a replacement whose
`COMMIT` fails, plaintext and keyed, and requires every publication to equal the committed
generation. No production code changed. With M19 applied, both parameters fail (published 2 while
committed 1); restored, they pass. The failed-replacement and commit-reports-failure tests
(invariant 2) are unchanged and still pass under M19, as expected.

**M7 (condition A2), reported as surviving, not killed.** Removing only the final row-count check
is redundant with two verified controls:

- the content digest covers every `index_meta` value except timestamps, `chunk_count` included,
  so a recorded count of n + 1 changes the digest and the open fails as `index_unreadable`
  (case `chunk_count = 5` in the tamper test still fails closed under M7);
- the per-block check fails as soon as a scan meets more rows than `chunk_count`.

Corrupted or malformed data still fails closed under M7: all 16 tamper cases pass. The digest has
its own negative control, M7c (digest comparison removed, row-count check kept), which 5 tamper
cases kill, and M7b (both removed) is killed by 6. The mutation score is reported as 21 of 22
killed with M7 surviving.

Second run: 2026-12-13, same runner, baseline 44 passed, log in `mutation_log.json`.

## AI review follow-ups (regression tests; each fails on 282cfe7)

An independent AI review (not a human review) of commit 282cfe7 reported eight findings. Each fix
below has a test that fails on 282cfe7 and passes after the fix (18 failing cases before, all
passing after).

| Finding | Fix | Test |
|---|---|---|
| A NumPy `MemoryError` inside a guarded keyed scan reached the SQLCipher probe; the probe's own `MemoryError` or a busy/locked/I/O error read as corruption | Scans map their own `MemoryError` to `index_resource_exhausted`; the probe returns "cannot decide" for its own resource failures | `test_a_numpy_memory_error_inside_a_keyed_scan_never_reaches_the_probe[cached,streamed]`, `test_the_probe_cannot_decide_on_its_own_resource_failure[4 cases]` |
| `retire()` on a closed store silently did nothing | Raises `RuntimeError` | `test_retiring_a_closed_store_is_an_error_and_leaves_the_file_active` |
| A row added behind the header escaped as a raw `ValueError` | Scan fails `index_unreadable` on more rows than `chunk_count` | `test_a_row_added_behind_the_header_fails_as_unreadable[cached,streamed]` |
| A first open interrupted after `journal_mode = WAL` left a permanently unreadable file | A writable open finishes the initialisation | `test_a_first_open_interrupted_before_the_schema_commit_is_finished[plaintext,keyed]` |
| The probe opened read-write, even for read-only stores, and could create a missing file | `mode=ro` / `mode=rw` URI | `test_the_probe_never_creates_a_missing_file[2 cases]`, `test_a_read_only_probe_leaves_the_files_untouched` |
| File-system `OSError`s escaped uncategorised, with the path in the message | Mapped to `index_unreadable`, original chained | (code path; covered by review, no fault injection) |
| A failed rollback kept the connection, and the file's write lock | Connection discarded | `test_a_failed_rollback_discards_the_connection_and_its_write_lock[mutate,commit]` |
| Unkeyed open of a non-SQLite header is `index_key_mismatch` | Accepted and documented (contract implementation record) | — |
| Closed or retired stores answered `[]` to an empty question | Usability checked first | `test_closed_and_retired_stores_fail_before_an_empty_answer` |
| `load_ms` missing from `stats()` | Added | `test_cache_reports_only_content_free_counters` |
| C5 test lost reader-thread exceptions | Errors collected and asserted | `test_c5_no_call_returns_rows_after_retirement_returns` (now fails when retired calls raise `RuntimeError`) |

## Benchmark

Run on 2026-12-13 at 695ad69 through the dotenv-isolated launcher. Machine: Windows 11, 12 logical CPUs (AMD family 25), Python 3.14.3, NumPy 2.5.3, SQLite 3.50.4, SQLCipher 4.12.0, chromadb 1.5.9. The workload is 5,000 random unit vectors per index with HashingEmbedder (seed 20261213).

Chroma ran in the same process tree, on the same machine and workload. Following decision 2 (B1), relative thresholds compare against that same-run Chroma, not the S0 figures. All values are p95 in ms unless stated otherwise. A value shown as A / B is plaintext / keyed. **No threshold was relaxed.** A miss is reported as a miss.

| | Threshold | 384-d | 1,024-d | Same-run Chroma (384 / 1,024) | Verdict |
|---|---|---|---|---|---|
| P1 | Warm top-12 query: ≤ 3 ms at 384-d, ≤ 5 ms at 1,024-d | 2.07 / 2.07 | 4.81 / 4.85 | 7.67 / 8.38 | pass (1,024-d within 4%) |
| P2 | Filtered query ≤ 5 ms | 1.52 / 1.62 | 4.19 / 4.84 | 37.1 / 29.0 | pass (keyed 1,024-d within 4%) |
| P3 | Dense retrieval ≤ 5 ms, and not above Chroma | 2.35 / 2.25 | **7.86 / 9.19** | 9.19 / 11.0 | **miss at 1,024-d (absolute 5 ms)**; below Chroma at both sizes |
| P4 | Hybrid retrieval not above Chroma | 23.5 / 22.9 | 27.1 / **36.7** | 44.0 / 35.0 | **keyed 1,024-d misses (+1.7 ms, +5%)**; the rest pass |
| P5 | Cold open, verification and first query: ≤ 500 ms plaintext, ≤ 1,000 ms keyed (with integrity and digest checks) | 397 / 683 | 473 / 881 | 2,500 / 2,413 | pass |
| P6 | Replacement ≤ 3 s, keyed at 5,000 × 1,024 | 741 / 1,064 | 1,055 / 1,530 | 21,317 / 20,719 | pass |
| P7 | `reset()` ≤ 2 s; expiry removal ≤ 1 s | 64 / 491; 5 / 6 | 30 / 623; 5 / 6 | 1,839 / 1,424; 13 / 15 | pass |
| P8 | 8 threads × 40 queries: no errors; p95 ≤ 25 ms; throughput ≥ 2× Chroma | 17.9 / 15.8; 572 / 555 q/s | **32.7 / 34.1**; 286 / 284 q/s | 71.4 / 64.6; 131 / 131 q/s | **p95 misses at 1,024-d**; errors and throughput pass |
| P9 | Peak working-set increase, one open index: ≤ Chroma | 38.4 / 38.6 MB | 99.5 / 99.9 MB | 82.3 / 112.0 MB | pass |
| P10 | End-to-end interactive budget | — | — | — | not measurable until S2 wires callers |
| P11 | C1: accounted bytes ≤ ceiling | test `test_c1_accounted_bytes_never_exceed_the_ceiling` passes (ceiling 32 MB, 10 maximum-size indexes) | | | pass |
| P12 | C2: peak increase at 1, 8 and 32 indexes ≤ ceiling (256 MB) + single-index P9 | 35.5, 83.6, **317.7 MB** (bound 294.4) | 96.9, 186.2, 348.2 MB (bound 355.5) | — | **miss at 32 × 384-d (+23 MB)**; the cache's own peak stayed at 236 MB, under its ceiling |
| P13 | C4 (8 query threads, one replacement every 500 ms): no errors; no mixed generations; query p95 on other indexes ≤ 25 ms | 0 errors, 0 mixed; **139.9 / 174.4 ms** | — | — | **latency miss**; correctness passes |
| C3 | Eviction churn over 16 maximum-size 1,024-d indexes (5 rounds) | — | p50 186.9, p95 277.6 ms; 0 errors; 67 evictions | — | reported (no threshold) |

### Analysis of the misses (from reading the code and the figures; not yet confirmed by profiling)

- **P13, P8 at 1,024-d, and the P4 keyed case look like GIL contention from Python-level per-row work.** A full scan validates, hashes and decodes every row in Python. Three operations run that scan:
  - a cache load after each replacement;
  - the replacement itself, through its digest;
  - `_fetch_rows`, through its JSON parse.

  While a 5,000-row scan runs (about 200–400 ms), queries on *other* indexes wait for the interpreter, not for any SQLite lock. Possible remedies, each an owner decision before the S3 gate:
  - vectorise validation and decoding (one `frombuffer` per block);
  - move the digest into a C-level hash over a concatenated buffer;
  - cap how much loading work one replacement triggers.

  None of these changes what is verified.
- **P3 at 1,024-d.** The exact kernel takes about 2 ms of the 7.9 ms. The rest is selection, row fetch and JSON decoding of the candidate pool. The same remedies apply.
- **P12 at 32 × 384-d.** The excess (about 81 MB above the cache's 236 MB) is per-store overhead outside the accounted cache: 32 SQLite connections, each with its default page cache, and their Python objects. Contract §5.1 item 4 already says the ceiling covers accounted allocations, not process memory. The P12 bound, however, is stated against the process figure. Options:
  - set a small per-connection `cache_size`;
  - close idle stores;
  - have the owner restate P12.
- **Same-run Chroma differs from the S0 Chroma figures** (P4 hybrid: 44.0 / 35.0 ms here, against 36.9 / 43.4 ms in S0). Relative verdicts therefore use the same-run figures, never the S0 table.

The S3 gate re-measures all of this on Linux with the repository benchmark group. These Windows figures are indicative only.
