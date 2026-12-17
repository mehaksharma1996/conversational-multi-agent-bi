# Windows P13 on the fused-normalisation candidate: amendment A1 20 % rule

Windows performance stays visible under amendment A1 (contract section 15, decision 11). This
record applies the 20 % regression rule to the P9 candidate. The baseline is
`windows-p13-99800da.md`, and it is not changed. Per configuration (backend x dimension x
interface), the median of the four round p95 values is compared:
regression = (candidate - baseline) / baseline. The rule covers the array, array-cached and
array-bound paths. `list` and `production-list` ran one round each, as in the baseline, and are
regression evidence only. The candidate does not change the list path, so their movement is
run-to-run variance. Indicative, AI-produced measurement, not a human review.

Same methodology and machine as the baseline. Each round is a fresh process: 5,000 chunks,
eight readers, four indexes, seed 20261213, eight seconds, rotated case order, AC power. Agent
processes were sampled at every child boundary, and no round was busy or excluded. The driver is
the baseline driver with only the commit changed. The benchmark's native `array-bound` builds the
same workspace-bound wrapper as the baseline driver's partial; `child_concurrency` is
byte-identical to `8c7d44a`. Python 3.14.3, NumPy 2.5.3, SQLCipher 4.12.0 community, 161 lock pins
checked. Candidate source: `src/` of the fix commit (blob `ee0928ac` of
`src/documents/sqlite_index.py`).

|Interface|Backend|Dim|Baseline rounds|Baseline median|Candidate rounds|Candidate median|Change|Over 20 %|Candidate rounds over 25|
|---|---|---|---|---|---|---|---|---|---|
|array-bound|sqlite|384|24.33, 22.23, 21.40, 32.93|23.28|24.69, 23.48, 23.86, 21.65|23.67|+1.7 %|no|0/4|
|array-bound|sqlite-keyed|384|28.44, 30.42, 29.22, 34.56|29.82|29.24, 26.78, 31.29, 28.97|29.11|-2.4 %|no|4/4|
|array-bound|sqlite|1024|27.55, 24.17, 31.18, 50.98|29.37|23.72, 23.91, 24.92, 24.17|24.04|-18.1 %|no|0/4|
|array-bound|sqlite-keyed|1024|41.25, 42.29, 39.44, 47.34|41.77|33.07, 32.10, 33.72, 42.81|33.40|-20.0 %|no|4/4|
|array-cached|sqlite|384|27.08, 23.87, 31.84, 33.05|29.46|23.27, 22.26, 23.16, 22.66|22.91|-22.2 %|no|0/4|
|array-cached|sqlite-keyed|384|29.35, 28.94, 36.61, 37.19|32.98|28.82, 30.76, 30.26, 27.09|29.54|-10.4 %|no|4/4|
|array-cached|sqlite|1024|30.76, 26.92, 34.46, 35.17|32.61|28.42, 25.22, 24.61, 24.87|25.04|-23.2 %|no|2/4|
|array-cached|sqlite-keyed|1024|40.91, 39.01, 43.52, 43.96|42.22|36.08, 32.84, 32.92, 35.56|34.24|-18.9 %|no|4/4|
|array|sqlite|384|13.51, 16.89, 18.54, 12.43|15.20|13.45, 13.94, 14.15, 14.12|14.03|-7.7 %|no|0/4|
|array|sqlite-keyed|384|15.80, 18.85, 30.91, 15.77|17.32|16.87, 17.43, 17.22, 16.16|17.05|-1.6 %|no|0/4|
|array|sqlite|1024|15.49, 20.18, 16.57, 17.28|16.93|16.13, 15.98, 15.79, 16.01|16.00|-5.5 %|no|0/4|
|array|sqlite-keyed|1024|19.50, 43.05, 49.45, 20.34|31.69|21.25, 21.26, 27.08, 23.92|22.59|-28.7 %|no|1/4|
|list|sqlite|384|16.52|16.52|12.22|12.22|-26.0 %|no|0/1|
|list|sqlite-keyed|384|91.27|91.27|28.49|28.49|-68.8 %|no|1/1|
|list|sqlite|1024|40.74|40.74|14.77|14.77|-63.7 %|no|0/1|
|list|sqlite-keyed|1024|280.03|280.03|57.61|57.61|-79.4 %|no|1/1|
|production-list|sqlite|384|15.46|15.46|13.45|13.45|-13.0 %|no|0/1|
|production-list|sqlite-keyed|384|61.07|61.07|60.30|60.30|-1.3 %|no|1/1|
|production-list|sqlite|1024|123.35|123.35|124.57|124.57|+1.0 %|no|1/1|
|production-list|sqlite-keyed|1024|442.94|442.94|368.70|368.70|-16.8 %|no|1/1|

Rounds: 56; array-family configurations over +20 %: 0; errors+mixed+exceptions: 0; candidate rounds over 25 ms: 24

No array-family configuration regresses by more than 20 %. Every round had zero query errors,
zero mixed-generation results and zero exceptions. Under the original contract, Windows P13 still
exceeds 25 ms in 24 of 56 rounds (keyed cached and bound paths in every round). That stays
recorded. A1 does not make it binding: P13 is binding on the controlled Linux run.
