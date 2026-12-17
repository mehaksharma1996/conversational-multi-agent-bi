# Windows development-platform baseline at `99800da` (P13 and P9)

Committed record of the controlled Windows measurements of candidate
`99800da40588c460de180f5692b6ad0fdcca3cf2`. It is the baseline for the 20 % Windows regression rule
in contract section 15, decision 11 (amendment A1). Under the original contract these P13 results
are **failures** and stay recorded as such. Indicative measurements, AI-produced, not a human review.

**Machine.** Windows 11 10.0.26300, AMD Family 25 Model 80, 12 logical CPUs, AC power. Python 3.14.3,
NumPy 2.5.3, SQLCipher 4.12.0 community, 161 lock pins checked. Competing agents paused by the owner;
CPU of agent processes sampled at each child boundary.

## P13, other-index query p95 (ms)

Each round is a fresh process: 5,000 chunks, eight readers, four indexes, seed 20261213, eight
seconds, one index replaced 500 ms after the previous replacement finishes. Rounds 1-4 rotate the
case order. `list` and `production-list` ran one round only (the driver measures them in round 1).
Threshold under the original contract: 25 ms.

|Path|Backend|Dim|Rounds p95|Median|Over 25|
|---|---|---|---|---|---|
|array-bound (API, workspace-bound)|sqlite|384|24.33, 22.23, 21.40, 32.93|23.28|1/4|
|array-bound|sqlite-keyed|384|28.44, 30.42, 29.22, 34.56|29.82|4/4|
|array-bound|sqlite|1024|27.55, 24.17, 31.18, 50.98|29.37|3/4|
|array-bound|sqlite-keyed|1024|41.25, 42.29, 39.44, 47.34|41.77|4/4|
|array-cached (API, benchmark wrapper)|sqlite|384|27.08, 23.87, 31.84, 33.05|29.46|3/4|
|array-cached|sqlite-keyed|384|29.35, 28.94, 36.61, 37.19|32.98|4/4|
|array-cached|sqlite|1024|30.76, 26.92, 34.46, 35.17|32.61|4/4|
|array-cached|sqlite-keyed|1024|40.91, 39.01, 43.52, 43.96|42.22|4/4|
|array (MCP, Streamlit)|sqlite|384|13.51, 16.89, 18.54, 12.43|15.20|0/4|
|array|sqlite-keyed|384|15.80, 18.85, 30.91, 15.77|17.33|1/4|
|array|sqlite|1024|15.49, 20.18, 16.57, 17.28|16.93|0/4|
|array|sqlite-keyed|1024|19.50, 43.05, 49.45, 20.34|31.70|2/4|
|list (original, regression evidence)|sqlite|384|16.52|16.52|0/1|
|list|sqlite-keyed|384|91.27|91.27|1/1|
|list|sqlite|1024|40.74|40.74|1/1|
|list|sqlite-keyed|1024|280.03|280.03|1/1|
|production-list (diagnostic)|sqlite|384|15.46|15.46|0/1|
|production-list|sqlite-keyed|384|61.07|61.07|1/1|
|production-list|sqlite|1024|123.35|123.35|1/1|
|production-list|sqlite-keyed|1024|442.94|442.94|1/1|

56 valid rounds: 36 above 25 ms; 14 of 20 configuration medians above 25 ms. Every round: 0 errors,
0 mixed-generation results, 0 thread exceptions, four cold loads, every started replacement
completed. Totals: 100,560 queries, 345 replacements (311 completed inside the window). One further
round (round 2, array-cached, plaintext 384, p95 23.98) was **invalid**: the driving agent process
used 4.0 s of CPU during it. It is excluded from the table, kept in the raw log, and was re-measured.

## P9, peak working-set increase (MiB, Windows upper bound)

PeakWorkingSetSize cannot be reset on Windows, so each value is an upper bound. Three fresh
processes per row; 5,000 chunks; 200 queries. Limits: 82.8 MiB at 384-d, 104.7 MiB at 1,024-d.

|Backend|Dim|Interface|R1|R2|R3|Median|Over limit|
|---|---|---|---|---|---|---|---|
|sqlite|384|list|23.766|23.793|23.828|23.793|0|
|sqlite|384|array|30.887|30.926|30.918|30.918|0|
|sqlite|384|array-cached|40.656|40.562|40.578|40.578|0|
|sqlite|384|array-bound|40.660|40.648|40.613|40.648|0|
|sqlite-keyed|384|list|23.980|24.000|23.871|23.980|0|
|sqlite-keyed|384|array|31.094|31.078|31.117|31.094|0|
|sqlite-keyed|384|array-cached|40.762|40.742|40.797|40.762|0|
|sqlite-keyed|384|array-bound|40.691|40.781|40.648|40.691|0|
|sqlite|1024|list|60.449|60.543|60.340|60.449|0|
|sqlite|1024|array|80.094|80.082|80.074|80.082|0|
|sqlite|1024|array-cached|**121.168**|103.762|103.652|103.762|1|
|sqlite|1024|array-bound|103.863|104.102|103.980|103.980|0|
|sqlite-keyed|1024|list|60.785|60.539|60.555|60.555|0|
|sqlite-keyed|1024|array|80.145|80.137|80.059|80.137|0|
|sqlite-keyed|1024|array-cached|104.301|103.992|104.223|104.223|0|
|sqlite-keyed|1024|array-bound|104.074|104.410|**120.820**|104.410|1|

The two individual exceedances are unresolved P9 acceptance blockers under A1-M. P12 passed all six
configurations on Windows.

## Reproduction

The drivers are git-ignored local evidence (`work/sprint3/p13-99800da/matrix.py`,
`matrix_busyretry.py`, `rounds.jsonl`; `work/sprint3/p9-99800da/memory.py`, `memory.jsonl`). They
call `scripts/document_index_benchmark.py` children unchanged, adding only phase timing, the
`array-bound` variant (`CachingTextEmbedder(..., bind_workspace=True)`) and machine checks.
