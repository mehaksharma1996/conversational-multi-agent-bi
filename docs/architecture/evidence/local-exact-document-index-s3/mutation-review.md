# S3 negative controls on Windows

Python 3.14.3, source 96df1c3 plus the strengthened replacement assertion in this
commit. Mutations ran in disposable copies through `python -m scripts.run_pytest`.
The N-series baseline passed 34 tests. The combined M-series and revised N1
selection passed 45 tests unmodified. The dedicated digest selection passed 18.

## New controls

N1 originally survived. A stale ranking can fetch new rows at old positions.
The test now compares ordered IDs and distances to a fresh query on the replacement.
With the generation recheck removed, the first result was g2-c-id-7 at distance 0
instead of g2-c-id-209 at 0.5420293211936951. The revised test failed as intended.
All 36 unmodified S3 tests passed. Each remaining mutation below failed its
targeted test before the independent N1 assertion was added.

| ID | Mutation | Detection |
|---|---|---|
| N2 | Partition without boundary ties | Stable sort prefix comparison |
| N3 | BLAS matrix-vector scoring | 1,024-dimensional streamed equality |
| N4 | Skip metadata filename equality | Column validation reference |
| N5 | Omit metadata length in digest | Column validation reference |
| N6 | Force locked scoring | Concurrent scoring |
| N7 | Check closure before retirement | Deletion during retrieval |
| N8 | Drop integer position check | Noninteger position refusal |

## Regression set

The [S1 mutation definitions](../local-exact-document-index-s1/mutate.py) supplied
the cases. M1 and M2 now perturb the partitioned prefix, M3 targets the relocated
filter, M5b targets the shared snapshot check, M11 targets the ranking error
handler and M15 replaces vecdot. The original script alone does not reproduce
these updated anchors. The following controls caused an observed test failure.

| ID | Failing test |
|---|---|
| N1 | `test_a_replacement_while_scoring_is_redone_on_one_generation` |
| M1 | `test_r1_every_query_matches_the_float64_reference` |
| M2 | `test_r2_exact_ties_are_bitwise_equal_and_ordered_by_position` |
| M3 | `test_filename_filter_is_applied_before_ranking` |
| M4 | `test_r1_every_query_matches_the_float64_reference` |
| M5 | `test_second_process_sees_replacement_and_retirement` |
| M5b | `test_every_replacement_advances_the_generation_even_with_identical_content` |
| M6 | `test_scope_swapped_file_fails_closed` |
| M7b | `test_tampered_or_malformed_files_fail_closed_at_open` |
| M7c | `test_tampered_or_malformed_files_fail_closed_at_open` |
| M8 | `test_recreated_file_never_uses_an_entry_of_the_old_file` |
| M9 | `test_failed_replacement_keeps_the_previous_generation_and_caches_nothing_new` |
| M10 | `test_second_process_sees_replacement_and_retirement` |
| M11 | `test_numpy_memory_error_is_a_resource_failure_and_caches_nothing` |
| M12 | `test_r1_rank_rule_needs_2tau_not_tau` |
| M13 | `test_evicted_entry_still_referenced_keeps_counting_until_released` |
| M14 | `test_publication_after_invalidation_or_retirement_is_never_resident` |
| M15 | `test_r2_tie_order_survives_the_streaming_path` |
| M16 | `test_model_identity_mismatch_fails_closed` |
| M18 | `test_key_mismatches_fail_closed_and_leave_the_file_untouched` |
| M19 | `test_a_writer_never_publishes_an_uncommitted_generation` |

Two controls require separate interpretation.

- **M7 survived** as in S1. The intact digest covers the count. All 16 tamper
  tests passed. Removing both checks (M7b) and removing the digest check alone
  (M7c) each failed a tamper test. Keep both checks.
- **M17 survived the old test selection** when only the writer omitted filename
  and metadata. The independent column-wise reader still rejected the damaged
  digest, so all 16 refusal tests passed. The same writer mutation failed
  `test_the_stored_digest_matches_an_independent_framing[plaintext]`. Removing
  the filename and the metadata length and payload from the block digest too
  failed `test_tampered_or_malformed_files_fail_closed_at_open` at statement 11.
  Keep the independent framing test and both variants for future runs.
