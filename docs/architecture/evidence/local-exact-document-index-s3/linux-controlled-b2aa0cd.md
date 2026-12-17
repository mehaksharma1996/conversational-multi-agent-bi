# Controlled Linux acceptance run on the P9 candidate (`b2aa0cd`)

Run 49698995970 of `.github/workflows/sec2-linux-benchmark.yml` (push, success). Commit
`b2aa0cd4a867656868179cc6fd8c6fee936ee42c` has production code identical to `3079a6e` (the fused
array-path normalisation). The runner was Azure AMD EPYC 9V74 with 4 vCPU, kernel 7.0.0-1020-azure,
Python 3.12.16, NumPy 2.5.3, SQLite 3.46.1 and SQLCipher 4.12.0 community; `pip check` was clean
and there were no competing jobs. This is a shared hosted runner, not production hardware, and the
record makes no production-hardware claim. It is an indicative, AI-produced record, not a human
review.

Amendment A1 makes P13 binding on this run: four rotated rounds per case, every round reported.
A1-M makes P9 binding on both platforms: three rotated runs per case, every run against the limit.
Below is the workflow summary, verbatim. Before the fix, the 1,024-d array-cached and array-bound P9
peaks were 102.65–102.98 MiB and uncached array was 80.28–80.59 MiB
(`linux-controlled-3aa9b6a-bf20709.md`). On the candidate they are 83.43–83.63 MiB and
42.57–42.73 MiB. That is about 21 MiB of headroom under 104.7 MiB, against about 1.8 MiB before.

The standard group gives 58 of 58 verdicts pass and 0 fail, which covers P1–P10, P12 at 1, 8 and 32
indexes, and P13 single-round. P11 (`tests/test_sqlite_document_index_cache.py`,
`tests/test_document_index_s3.py`) had 83 passed.


Environment: Linux-7.0.0-1020-azure-x86_64-with-glibc2.43, 4 logical CPUs, Python 3.12.16, NumPy 2.5.3, SQLite 3.46.1, SQLCipher 4.12.0 community, seed 20261213. Rounds: P13 4, P9 3.
Shared-runner hardware is not production hardware; no production-hardware claim is made.

## P13 (other-index query p95, limit 25 ms)

|Case|Interface role|Round p95 ms|Median|Rounds over 25|Errors|Mixed|Exceptions|Max steal|Contended rounds|Strict (every round)|Median outcome|
|---|---|---|---|---|---|---|---|---|---|---|---|
|sqlite/384/array|MCP, Streamlit (production)|10.19, 10.26, 10.30, 10.77|10.28|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/384/array-cached|API, benchmark cache wrapper (production)|12.18, 11.55, 11.46, 11.60|11.57|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/384/array-bound|API, workspace-bound as composed (production)|10.92, 11.29, 11.61, 11.48|11.39|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/384/list|original list workload (regression evidence)|10.37, 9.78, 10.03, 10.15|10.09|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/384/array|MCP, Streamlit (production)|10.78, 10.87, 10.78, 11.12|10.82|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/384/array-cached|API, benchmark cache wrapper (production)|12.36, 13.04, 12.33, 12.49|12.43|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/384/array-bound|API, workspace-bound as composed (production)|12.87, 13.23, 13.14, 12.52|13.01|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/384/list|original list workload (regression evidence)|10.81, 10.72, 10.98, 10.83|10.82|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/1024/array|MCP, Streamlit (production)|13.72, 13.52, 13.62, 13.96|13.67|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/1024/array-cached|API, benchmark cache wrapper (production)|15.12, 14.96, 15.44, 15.51|15.28|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/1024/array-bound|API, workspace-bound as composed (production)|15.17, 15.01, 16.29, 14.96|15.09|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite/1024/list|original list workload (regression evidence)|13.70, 13.77, 13.55, 13.62|13.66|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/1024/array|MCP, Streamlit (production)|14.44, 14.71, 15.05, 14.93|14.82|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/1024/array-cached|API, benchmark cache wrapper (production)|17.36, 15.59, 17.14, 16.66|16.90|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/1024/array-bound|API, workspace-bound as composed (production)|15.75, 16.81, 17.07, 17.39|16.94|0/4|0|0|0|0.0%|0|pass|pass|
|sqlite-keyed/1024/list|original list workload (regression evidence)|14.13, 14.11, 15.29, 14.85|14.49|0/4|0|0|0|0.0%|0|pass|pass|

## P9 (peak working-set increase, every run against the limit)

|Case|Peaks MiB|Median|Limit|Exceedances|Peak source|Reset at baseline|Outcome|
|---|---|---|---|---|---|---|---|
|sqlite/384/list|24.96, 25.02, 25.01|25.01|82.8|0|VmHWM|True|pass|
|sqlite/384/array|17.50, 17.35, 17.49|17.49|82.8|0|VmHWM|True|pass|
|sqlite/384/array-cached|33.64, 33.64, 33.65|33.64|82.8|0|VmHWM|True|pass|
|sqlite/384/array-bound|33.50, 33.60, 33.64|33.60|82.8|0|VmHWM|True|pass|
|sqlite-keyed/384/list|24.93, 24.93, 24.94|24.93|82.8|0|VmHWM|True|pass|
|sqlite-keyed/384/array|17.39, 17.42, 17.41|17.41|82.8|0|VmHWM|True|pass|
|sqlite-keyed/384/array-cached|33.57, 33.55, 33.55|33.55|82.8|0|VmHWM|True|pass|
|sqlite-keyed/384/array-bound|33.57, 33.57, 33.55|33.57|82.8|0|VmHWM|True|pass|
|sqlite/1024/list|61.12, 61.08, 61.21|61.12|104.7|0|VmHWM|True|pass|
|sqlite/1024/array|42.73, 42.57, 42.59|42.59|104.7|0|VmHWM|True|pass|
|sqlite/1024/array-cached|83.60, 83.49, 83.43|83.49|104.7|0|VmHWM|True|pass|
|sqlite/1024/array-bound|83.63, 83.58, 83.49|83.58|104.7|0|VmHWM|True|pass|
|sqlite-keyed/1024/list|61.12, 61.05, 61.12|61.12|104.7|0|VmHWM|True|pass|
|sqlite-keyed/1024/array|42.63, 42.63, 42.62|42.63|104.7|0|VmHWM|True|pass|
|sqlite-keyed/1024/array-cached|83.48, 83.47, 83.48|83.48|104.7|0|VmHWM|True|pass|
|sqlite-keyed/1024/array-bound|83.48, 83.47, 83.46|83.47|104.7|0|VmHWM|True|pass|

|Native control (64 MiB)|Peak delta MiB|Detected|
|---|---|---|
|numpy|65.0|True|
|sqlite|71.3|True|
|sqlcipher|72.5|True|
