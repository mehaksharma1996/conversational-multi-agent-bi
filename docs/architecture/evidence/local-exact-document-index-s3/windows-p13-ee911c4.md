# Plaintext P13 diagnostic comparison

The candidate missed the 25 ms limit in all four rounds. Switching to locked scoring
lowered p95 in every round but still missed the limit. Reverting only the validator
increased p95 in the two rounds where the base passed. Neither change alone recovers
the base behaviour. These observations do not establish a single cause.

## Method

Windows 11 build 26300, Ryzen 5 7530U, 12 logical processors, 16 GB RAM, Balanced
power plan, battery operation sampled at 25%. CPython 3.14.3, NumPy 2.5.3, default
5 ms thread switch interval. No OMP, MKL or OpenBLAS environment overrides observed.
Other development work was active. Host variability is substantial, especially in the
first two rounds. Treat this as diagnostic evidence and repeat under stable power and load.

Each row used a fresh Python process and temporary directory. Run
`scripts.document_index_benchmark.child_concurrency("sqlite", 384, 5000, 8.0, workdir)`
with seed 20261213, eight readers over four indexes and a 500 ms pause after each
replacement on index zero. Use the ee911c4 driver throughout. The base module matched
the Git blob at 655cf4f. Cases in execution order follow.

- **base** uses 655cf4f.
- **current** uses ee911c4.
- **locked** uses ee911c4 with `_query_unlocked_scoring` returning `None` to force the existing locked path.
- **validate** uses ee911c4 with only `_validate_block` taken from 655cf4f.

The limit applies to the other indexes. The replaced index includes lock wait.
The mixed counter detects returned rows spanning generations. It cannot prove that
every observed generation was committed.

| Round | Case | Other p95 (ms) | Other queries | Replaced p95 (ms) | Errors | Mixed |
|---|---|---:|---:|---:|---:|---:|
| 1 | base | 149.556 | 794 | 900.833 | 0 | 0 |
| 1 | current | 108.446 | 723 | 919.804 | 0 | 0 |
| 1 | locked | 74.712 | 822 | 925.59 | 0 | 0 |
| 1 | validate | 108.063 | 873 | 815.479 | 0 | 0 |
| 2 | current | 109.164 | 864 | 874.082 | 0 | 0 |
| 2 | locked | 46.708 | 1251 | 759.907 | 0 | 0 |
| 2 | validate | 76.837 | 903 | 943.314 | 0 | 0 |
| 2 | base | 84.776 | 1209 | 720.449 | 0 | 0 |
| 3 | locked | 54.288 | 1221 | 675.504 | 0 | 0 |
| 3 | validate | 67.441 | 1087 | 749.998 | 0 | 0 |
| 3 | base | 22.033 | 1461 | 693.542 | 0 | 0 |
| 3 | current | 57.348 | 1375 | 641.53 | 0 | 0 |
| 4 | validate | 79.806 | 1041 | 758.781 | 0 | 0 |
| 4 | base | 22.768 | 1461 | 710.992 | 0 | 0 |
| 4 | current | 51.094 | 1536 | 606.03 | 0 | 0 |
| 4 | locked | 44 | 1405 | 719.925 | 0 | 0 |

## Follow-up probes

Four single runs retained unlocked scoring. These exploratory variants ran only
in the diagnostic process. All had zero reported errors and mixed results.
The smaller normalization slice alone merits a matched repeat. All missed 25 ms.

| Change relative to current | Other p95 (ms) | Other queries | Replaced p95 (ms) |
|---|---:|---:|---:|
| 8,192-value normalization slices, yield every 64 metadata rows, digest and scan in 64-row blocks | 119.323 | 273 | 5909.949 |
| Same with default scan size | 66.675 | 1239 | 636.113 |
| 8,192-value normalization slices only | 45.935 | 1304 | 642.099 |
| Unmodified candidate | 61.641 | 1310 | 660.430 |

## Scoring and normalization isolation

At 41c4e17 the index implementation was still identical to ee911c4. Single
plaintext runs with the same workload replaced the selection function with
the base stable sort (48.164 ms), the scoring function with base einsum
(45.019 ms), or both (44.828 ms). The unchanged control was 50.718 ms.
These changes alone did not recover the 25 ms budget.

| Normalization slice (values) | Other queries | Other p95 (ms) | Other maximum (ms) |
|---|---:|---:|---:|
| 2,000,000 (one slice) | 1542 | 90.859 | 408.427 |
| 4,096 | 1601 | 46.205 | 561.280 |
| 65,536 (current) | 1506 | 51.861 | 595.101 |

All seven runs reported zero errors and zero mixed results. A separate
instrumented run recorded 1,267 other-index reads that started and ended
with no writer or cache load observed. Only one exceeded 25 ms. Of 24
starting idle and ending during normalization, 22 exceeded 25 ms. These
endpoint samples show overlap, not time spent holding the interpreter
lock. The phase marker was shared and could be overwritten by overlapping
operations. No production tuning follows from these measurements alone.

Next, compare the combined locked path and original ranking functions
against the base with identical normalization slices. Include P8 and keyed
P13 in any candidate decision. The absolute threshold still applies.
