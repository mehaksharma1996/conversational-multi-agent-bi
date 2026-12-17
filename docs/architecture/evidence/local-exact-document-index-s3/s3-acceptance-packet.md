# SEC-2 S3 owner acceptance packet

This is the acceptance evidence for SEC-2 stage S3, under the contract
`docs/architecture/local-exact-document-index.md` as amended by A1 and A1-M (section 15, decision
11). It was prepared on 2026-12-16. This is an AI-produced summary of recorded evidence, not a
human review. Each claim links to the record that holds its numbers.

## 1. Candidate

| | |
|---|---|
| Production candidate | `3079a6e281c7aa284bab004bac2fe46d07dd6f12` (`src/documents/sqlite_index.py` blob `ee0928ac`) |
| Remote head (`sec2/s2-callers-config`, draft PR #260) | `f8af208` plus the commit that adds this packet (documentation only) |
| Local, unpushed | the R6 reference test (test only, local branch `sec2/s3-r6-local`); needs push authorization |

The production code (`src/`, `packages/`, `apps/`), `scripts/`, `config/` and both locks are
byte-identical at `f2ad102`, `3079a6e`, `7aa029c`, `b2aa0cd`, `8941854`, `f8af208` and the local R6 commit. The commits
after `3079a6e` change documentation, tests and CI only. Every verification below therefore
applies to the same production implementation. `f2ad102` is the pre-cherry-pick identity of
`3079a6e`, with the same `src/` and `tests/`; the full suite, evaluations, mutation controls and
Windows measurements ran on it.

## 2. R1–R10 (Windows and Linux)

| Item | Evidence | Windows | Linux |
|---|---|---|---|
| R1 | `test_r1_every_query_matches_the_float64_reference`, `test_r1_and_streamed_equality_at_1024_dimensions`, `test_r1_rank_rule_needs_2tau_not_tau`, the R4 export (5 fixtures × 2 backends) | pass (full suite, export) | pass (CI quality ×2 Python, export) |
| R2 | `test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position`, `test_r2_tie_order_survives_the_streaming_path`, `test_ties_straddling_the_kth_place_are_taken_in_position_order` | pass | pass |
| R3 | `test_r3_repeated_queries_are_byte_identical` (100 repeats) | pass | pass |
| R4 | `r4-bf20709.md` and `r4-replay-f8af208.md`: main comparison 11,036 distances, 0 violations, max 1.79e-7 (2τ = 2e-6), 8 excluded for platform-generated inputs; the replay on committed identical inputs compares all 1,040 replay distances, including the 8, with 0 violations and verdict `pass` against Linux 3.14 and 3.12 | pass | pass |
| R5 | `test_filename_filter_is_applied_before_ranking` (R1 on the filtered subset, fewer than k, empty), contract filename tests | pass | pass |
| R6 | `test_document_index_r6_threshold.py` (new, local R6 commit): accept sets equal the reference at 0.7, 0.01 and 2.0 except within τ, 64-d and 384-d, plaintext and keyed. Earlier boundary tests: `test_max_distance_keeps_a_chunk_exactly_at_the_threshold` and contract 2.0/0.01 | pass (local) | **pending: needs the `5254fa7` push** |
| R7 | `evals/v1` retrieval cases, `--index-backend sqlite` at `f2ad102`: 85/85, gates passed, per-case output identical to `99800da` and to Chroma apart from timings; metrics equal Chroma S0 (`retrieval-parity.md`) | pass | evaluation is platform-independent and offline |
| R8 | Precision@k identical per case and in aggregate (0.6) to Chroma S0; no exact corrections to review (`retrieval-parity.md`, re-run unchanged) | pass | as R7 |
| R9 | `dense_control` unchanged; hybrid and reranked evaluation cases pass; `tests/test_hybrid_retrieval.py` | pass | pass |
| R10 | `tests/test_document_index_contract.py` test bodies unchanged since `origin/main`; only the `sqlite` and `sqlite-keyed` parameters were added | pass | pass |

The Linux column rests on the CI `quality` jobs (ubuntu-latest, Python 3.12 and 3.14). At
`b2aa0cd`, `8941854` and `f8af208` those jobs passed in every push and pull-request run.

## 3. P1–P13

Binding platform: Linux for P1–P8, P10 and P13 (A1, controlled four-round run); both platforms
for P9, P11 and P12 (A1-M). Windows performance stays visible under the 20 % rule.

| Item | Binding | Linux, controlled (`3aa9b6a`, `bf20709`, `4bb3b23`: identical to `99800da`; candidate `b2aa0cd`, run 49698995970: `linux-controlled-b2aa0cd.md`) | Windows (candidate) | Outcome |
|---|---|---|---|---|
| P1–P8, P10 | Linux | 58/58 standard verdicts in every run, the candidate included | visible: all pass except P3 at 1,024-d (5.16 / 5.68 ms against 5 ms; 9.79 / 14.82 ms at `655cf4f`) | pass (Linux) |
| P9 | both | candidate: every run passes; 1,024-d cached/bound 83.43–83.63 MiB (pre-fix 102.65–102.98), uncached array 42.6 MiB (pre-fix 80.5) | 48/48 runs pass; 1,024-d cached/bound 85.98–86.57 MiB; standard group 23.8–60.5 MiB | pass |
| P11 | both | 83 passed every run, the candidate included | full suite (includes the cache-ceiling tests) | pass |
| P12 | both | pass at 1, 8, 32 indexes every run (candidate 1,024-d at 32: 280.5 MiB against 317.1) | pass at 1, 8, 32 indexes, 384-d and 1,024-d | pass |
| P13 | Linux | candidate: every round of all 16 cases < 25 ms (max 17.39 ms), 0 errors, 0 mixed, 0 exceptions; earlier runs max 14.69 / 18.64 ms | 20 % rule: no regression (+1.7 % to −28.7 %); 24/56 rounds > 25 ms, recorded, not binding | pass (Linux) |

## 4. Regression and evaluation

- Full suite at `f2ad102`: 5,826 passed, 25 skipped, 0 failed. At `99800da` it had 2 failures from
  the UTC-midnight defect (issue #242, test-only fix in draft PR #261, outside SEC-2); the same test
  file passes in isolation.
- CI at `4bb3b23`: 9 of 10 jobs green; `security` fails only on orjson PYSEC-2026-4403..4406,
  which S5 removes. Candidate CI (`b2aa0cd`, `8941854`, `f8af208`, push and pull request): 9 of 10
  green in every run; `security` fails only on orjson. One exception is noted under limitations.
- Evaluations: SQLite 85/85 at `f2ad102`, Chroma and SQLite 85/85 at `99800da`, 0 critical,
  identical per case apart from timings. No baseline change.

## 5. Verification controls

- `mutation_log_s3-p9-fused.json`: 43 of 44 controls killed on the candidate.
  - M17 (digest omits filename and metadata) is re-anchored to `_digest_block`. Its S1 anchor
    `_digest_row` has had no production caller since `1ea1a26`, so it had silently stopped
    testing anything.
  - W3 and W4 are re-anchored to the per-batch widening, and W5b is new.
- **M7 survives by design.** M7 removes only the recorded-count check. The intact content digest
  covers the count, so all 16 tamper tests still fail closed. Removing both the count and digest
  checks (M7b: 6 failed) or the digest check alone (M7c: 5 failed) is caught. The count check is
  defence in depth; it is kept and not relied on alone.
- Cache controls C1–C8: 8 of 8 killed on the candidate (`mutation_log_cache-p9-fused.json`). They
  were re-run because `embedding_cache.py` changed in `99800da` after the original log (`f905952`).
- R6 negative controls: a threshold shifted by ±1e-5 fails. `>` replaced by `>=` lies inside R6's τ
  exemption and is caught by the exact-threshold test.

## 6. Technical review of the candidate

- **Allocation.** The array path no longer holds the full float64 matrix. Each batch is widened
  exactly, normalised with the same `einsum` norm and float64 division, and written into the float32
  output before the next provider call. The extra memory is one batch of float64, not 39 MiB.
- **Bytes.** Stored bytes are identical: bitwise tests against `normalize_rows` cover mixed
  dtypes, byte orders, widths 1–1,024, batch sizes 1–1,000, zero and duplicate rows. R1, R4 and
  the evaluations are unchanged.
- **Errors.** Provider, count and width errors still precede a non-finite error, and non-finite
  values are still refused (test added).
- **Non-blocking maintenance items, deferred until after S3 and outside SEC-2 scope:**
  1. `_digest_row` is unused by production code. Tests and the diagnostic reference it, so it has
     no correctness implication.
  2. `scripts/document_index_p13_diagnostic.py` attributes array-path normalisation to
     `prepare.embed_arrays`, not `prepare.normalise`, and its slice ablation now affects only the
     list path. The diagnostic is not used by the benchmark scripts, either workflow or the
     acceptance summariser, so binding measurements are unaffected. Stage attribution only.
- **Not reproduced.** The two historical Windows P9 spikes (121.17 and 120.82 MiB at `99800da`)
  stay recorded with their cause unestablished. They did not recur in 36 targeted runs on the old
  implementation or in 48 runs on the candidate.

## 7. Remaining limitations

- Shared CI runners vary in hardware between runs, so Linux timings are host-dependent. The
  controlled run records the host, and no production-hardware claim is made.
- Windows P13 and Windows P3 at 1,024-d exceed the original thresholds. Both are recorded and,
  under A1, not binding.
- NumPy's normal sampler is platform-dependent for rare tail values (`r4-bf20709.md`). The replay
  compares identical inputs; the frozen fixture is unchanged.
- The CI `containers` job at `b2aa0cd` failed in Playwright browser installation (403 from
  `packages.microsoft.com`, "no longer signed"). This is runner infrastructure, before any project
  test ran. `containers` passed in the `b2aa0cd` pull-request run and in all later runs.

## 8. Reproduce

Each record lists its commands: `linux-controlled-3aa9b6a-bf20709.md`, `r4-bf20709.md`,
`windows-p9-fused.md`, `windows-p13-p9-candidate.md` and `mutate_s3.py`. The full suite is
`python -m scripts.run_pytest`. The evaluations are `python -m scripts.run_evaluations
--index-backend sqlite`.

## 9. Recommendation

Accept S3 for production candidate `3079a6e` (the same production code is at the remote head). Every
binding R and P item passes on its binding platform or platforms. P9, P11 and P12 pass on both
platforms with meaningful headroom. All 8 previously excluded R4 comparisons are closed. The one
open item is R6 on Linux: the new reference test passes on Windows and needs only its test-only
push and a CI `quality` run on Linux. Acceptance can be conditional on that run, or follow it.
