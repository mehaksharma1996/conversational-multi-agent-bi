# Controlled Linux acceptance runs at `3aa9b6a` and `bf20709` (amendment A1 / A1-M)

Record of the first two runs of `.github/workflows/sec2-linux-benchmark.yml`, the controlled Linux
run that amendment A1 makes binding for P1–P8, P10 and P13 (contract section 15, decision 11).
P9, P11 and P12 are binding on both platforms (A1-M). `src/` is identical at both commits and at
`99800da`; the commits between them change tests, scripts, CI and documentation only. Indicative,
AI-produced measurement record, not a human review. Shared GitHub-hosted runners are not
production hardware, and no production-hardware claim is made.

| | Run 1 | Run 2 |
|---|---|---|
| Commit | `3aa9b6a218dc69b518326f98a5f1343263d2432a` | `bf20709bc56cbd4cfc7544a87a9d4477f3e1fb6c` |
| Workflow run | 49681062294 (push), success | 49684111374 (push), success |
| Runner | AWS, Intel Xeon 6975P-C, 4 vCPU, 15.3 GiB RAM | Azure, AMD EPYC 9V74, 4 vCPU |
| Kernel | 7.0.0-1018-aws | 7.0.0-1020-azure |
| Software | Python 3.12.16, NumPy 2.5.3, SQLite 3.46.1, SQLCipher 4.12.0 community; `pip check` clean | same |
| Competing jobs | none in the job; process lists before and after are in the artifact | same |

The hosted pool assigned different hardware to the two runs. That is the reproducibility limit of
this evidence: results are stable within a run (round-to-round spread at most 2.4 ms) but move
between hosts (largest round p95 14.69 ms in run 1, 18.64 ms in run 2).

## P13, other-index query p95 (limit 25 ms), four rotated rounds per case

Every round is a fresh process: 5,000 chunks, eight readers, four indexes, seed 20261213, eight
seconds. Every round is reported. No round was invalid, contended (CPU steal above 5 %) or
excluded. Every round of both runs had zero query errors, zero mixed-generation results and zero
exceptions. Both the strict outcome (every round at or under 25 ms) and the median outcome pass for
every case in both runs.

| Case | Role | Run 1 rounds (ms) | Run 1 median | Run 2 median |
|---|---|---|---|---|
| sqlite/384/array | MCP, Streamlit | 8.03, 8.07, 7.83, 8.06 | 8.05 | 10.23 |
| sqlite/384/array-cached | API wrapper | 8.99, 9.27, 9.27, 9.32 | 9.27 | 11.66 |
| sqlite/384/array-bound | API as composed | 8.83, 8.97, 9.23, 9.07 | 9.02 | 11.50 |
| sqlite/384/list | regression evidence | 7.95, 7.90, 7.99, 8.14 | 7.97 | 10.39 |
| sqlite-keyed/384/array | MCP, Streamlit | 8.57, 8.32, 8.39, 8.44 | 8.41 | 11.01 |
| sqlite-keyed/384/array-cached | API wrapper | 9.91, 9.46, 9.58, 9.54 | 9.56 | 12.63 |
| sqlite-keyed/384/array-bound | API as composed | 9.87, 9.15, 9.54, 9.64 | 9.59 | 12.31 |
| sqlite-keyed/384/list | regression evidence | 8.57, 8.38, 8.47, 8.16 | 8.42 | 10.97 |
| sqlite/1024/array | MCP, Streamlit | 10.86, 10.40, 10.63, 10.61 | 10.62 | 14.00 |
| sqlite/1024/array-cached | API wrapper | 11.68, 11.77, 12.32, 12.17 | 11.97 | 16.31 |
| sqlite/1024/array-bound | API as composed | 11.67, 11.92, 12.10, 12.13 | 12.01 | 16.14 |
| sqlite/1024/list | regression evidence | 11.40, 10.86, 11.41, 11.22 | 11.31 | 14.54 |
| sqlite-keyed/1024/array | MCP, Streamlit | 11.34, 10.96, 10.80, 11.80 | 11.15 | 15.42 |
| sqlite-keyed/1024/array-cached | API wrapper | 12.33, 13.14, 13.38, 13.93 | 13.26 | 17.73 |
| sqlite-keyed/1024/array-bound | API as composed | 13.78, 12.27, 14.69, 13.86 | 13.82 | 18.29 |
| sqlite-keyed/1024/list | regression evidence | 11.90, 11.65, 11.48, 12.10 | 11.78 | 15.77 |

Run 2 rounds for the slowest cases: sqlite-keyed/1024/array-bound 18.64, 18.08, 16.63, 18.50;
sqlite-keyed/1024/array-cached 18.17, 16.92, 17.30, 18.24. The full per-round tables of both runs
are `summary.md` in each run's `sec2-linux-benchmark` artifact.

## P9, peak resident-set increase (VmHWM, reset at baseline), every run against the limit

Three rotated runs per case. Every run passed in both runs; a single exceedance would fail its
case. Native controls (64 MiB allocated through NumPy, SQLite and SQLCipher) were detected in both
runs (run 1: 65.0, 71.2, 72.7 MiB; run 2: 65.0, 71.3, 72.7 MiB).

| Case | Run 1 peaks (MiB) | Run 2 peaks (MiB) | Limit |
|---|---|---|---|
| 384/list (both backends) | 24.86–25.03 | 24.87–25.00 | 82.8 |
| 384/array (both backends) | 31.98–32.06 | 31.95–32.07 | 82.8 |
| 384/array-cached and array-bound (both backends) | 41.12–41.23 | 41.12–41.26 | 82.8 |
| 1024/list (both backends) | 61.04–61.12 | 61.05–61.21 | 104.7 |
| 1024/array (both backends) | 80.52–80.59 | 80.28–80.53 | 104.7 |
| sqlite/1024/array-cached | 102.76, 102.76, 102.84 | 102.68, 102.98, 102.84 | 104.7 |
| sqlite/1024/array-bound | 102.95, 102.84, 102.88 | 102.85, 102.84, 102.84 | 104.7 |
| sqlite-keyed/1024/array-cached | 102.82, 102.82, 102.65 | 102.74, 102.82, 102.82 | 104.7 |
| sqlite-keyed/1024/array-bound | 102.84, 102.84, 102.76 | 102.73, 102.76, 102.74 | 104.7 |

The 1,024-d cached and workspace-bound paths pass on Linux with only 1.7–2.0 MiB of margin. The
cause is the same as for the two Windows P9 exceedances recorded in `windows-p13-99800da.md`: the
array path held a full float64 matrix (39 MiB at 5,000 x 1,024) before normalising it.

## Standard group, P11 and P12

`run_benchmarks --only document_index`: 58 of 58 verdicts pass in each run, 0 fail. P1–P8 and P10
pass for every backend and dimension, and P12 passes at 1, 8 and 32 indexes. P11
(`tests/test_sqlite_document_index_cache.py`, `tests/test_document_index_s3.py`): 83 passed in
both runs.

## Reproduce

The workflow runs on every push to `sec2/s2-callers-config` and on `workflow_dispatch`. Its steps,
run locally on Linux:

```bash
python -m scripts.document_index_benchmark <work> p13-matrix 4 8 384,1024 \
  sqlite,sqlite-keyed array,array-cached,array-bound,list no-replace
python -m scripts.document_index_benchmark <work> p9-matrix 3 384,1024 \
  sqlite,sqlite-keyed list,array,array-cached,array-bound
python -m scripts.run_benchmarks --only document_index
python -m scripts.document_index_linux_acceptance p13-matrix.json p9-matrix.json --output summary.md
```
