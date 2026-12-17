# Windows P9 after fused array-path normalisation (SEC-2 A1-M)

Amendment A1-M makes P9 binding on Windows and Linux. At `99800da` two Windows runs exceeded the
1,024-d limit (121.17 MiB on plaintext array-cached, 120.82 MiB on keyed array-bound) (`windows-p13-99800da.md`). On Linux, the
same paths passed with only 1.7–2.0 MiB of margin (`linux-controlled-3aa9b6a-bf20709.md`). Those
historical exceedances stay recorded. This record measures the remedy. Indicative, AI-produced
record, not a human review.

## Cause

`_embed_arrays` copied every provider batch into one full-width matrix in the provider's dtype
(float64 for the caching wrapper: 39 MiB at 5,000 x 1,024). `normalize_rows` then wrote float32
output (20 MiB) beside it, so both matrices were alive at the peak. The uncached float32 path had
the same shape at half the size. An instrumented probe at `3aa9b6a` (36 runs, local) ruled out a
pre-baseline peak: `peak_before_baseline == baseline` in both outlier runs. It also showed the
cached 1,024-d working set at 103.6–104.1 MiB, with private commit at 104.25–104.93 MiB, so the
margin under 104.7 MiB was below 1 MiB by construction.

## Change

Each validated batch is widened exactly to float64, normalised with the same `einsum` norm and
float64 division as `normalize_rows`, and written straight into the float32 output before the
next provider call. The full float64 matrix is never held.

- **Stored bytes unchanged.** New tests compare the output bit for bit with
  `normalize_rows(concatenate(batches))` across mixed float16/32/64 batches in both byte orders,
  widths 1, 7, 33, 384 and 1,024, batch sizes 1, 3, 64 and 1,000, zero rows and duplicate rows.
  R1, R4 and the frozen evaluation outputs are unchanged.
- **Error precedence unchanged.** Provider, count and width errors are still raised before a
  non-finite value, and a non-finite value is still refused.
- **List path unchanged.** `normalize_rows` remains the list path and the reference.

## Windows measurement (local, quiet machine)

`python -m scripts.document_index_benchmark <work> p9-matrix 3 384,1024 sqlite,sqlite-keyed
list,array,array-cached,array-bound`. Each case had three rotated runs, each in a fresh child
process. Peak source: `PeakWorkingSetSize`, which cannot be reset, so the values are an upper
bound. Windows 11 10.0.26300, AMD Family 25 Model 80, 12 logical CPUs, Python 3.14.3, NumPy 2.5.3,
SQLite 3.50.4, SQLCipher 4.12.0 community, seed 20261213. Source tree: the fix commit (blob
`ee0928ac` of `src/documents/sqlite_index.py`).

| Case | Peaks after (MiB) | Limit | Exceedances | Peaks before, `99800da` (MiB) |
|---|---|---|---|---|
| sqlite/384/list | 23.77, 23.82, 23.79 | 82.8 | 0 | 23.77, 23.79, 23.83 |
| sqlite/384/array | 17.83, 17.68, 17.67 | 82.8 | 0 | 30.89, 30.93, 30.92 |
| sqlite/384/array-cached | 34.58, 34.54, 34.45 | 82.8 | 0 | 40.66, 40.56, 40.58 |
| sqlite/384/array-bound | 34.54, 34.57, 34.29 | 82.8 | 0 | 40.66, 40.65, 40.61 |
| sqlite-keyed/384/list | 23.88, 23.92, 23.99 | 82.8 | 0 | 23.98, 24.00, 23.87 |
| sqlite-keyed/384/array | 17.98, 17.73, 17.82 | 82.8 | 0 | 31.09, 31.08, 31.12 |
| sqlite-keyed/384/array-cached | 34.67, 34.45, 34.67 | 82.8 | 0 | 40.76, 40.74, 40.80 |
| sqlite-keyed/384/array-bound | 34.49, 34.79, 34.63 | 82.8 | 0 | 40.69, 40.78, 40.65 |
| sqlite/1024/list | 60.40, 60.43, 60.48 | 104.7 | 0 | 60.45, 60.54, 60.34 |
| sqlite/1024/array | 43.32, 43.32, 43.74 | 104.7 | 0 | 80.09, 80.08, 80.07 |
| sqlite/1024/array-cached | 86.23, 86.45, 86.22 | 104.7 | 0 | **121.17**, 103.76, 103.65 |
| sqlite/1024/array-bound | 86.56, 86.04, 85.98 | 104.7 | 0 | 103.86, 104.10, 103.98 |
| sqlite-keyed/1024/list | 60.56, 60.56, 60.60 | 104.7 | 0 | 60.79, 60.54, 60.56 |
| sqlite-keyed/1024/array | 43.63, 43.28, 43.64 | 104.7 | 0 | 80.15, 80.14, 80.06 |
| sqlite-keyed/1024/array-cached | 86.30, 86.31, 86.57 | 104.7 | 0 | 104.30, 103.99, 104.22 |
| sqlite-keyed/1024/array-bound | 86.45, 86.30, 86.46 | 104.7 | 0 | 104.07, 104.41, **120.82** |

The two historical exceedances (121.17 and 120.82 MiB, about 17 MiB above their runs' neighbours) did not reproduce in 36 targeted runs at `3aa9b6a`. Their mechanism is therefore not established, and this record does not claim to explain them. What the fix removes is the 39 MiB float64 matrix that set the steady-state peak within 1 MiB of the limit. It is an inference, not a measurement, that an excess of the same size on the new 86 MiB steady state would stay under 104.7 MiB.

The native controls were all detected: NumPy 64.0, SQLite 75.9 and SQLCipher 77.5 MiB peak delta
for 64 MiB allocated. The cached and bound 1,024-d paths now have about 18 MiB of margin.

## Pending for this candidate

- Linux P9 and P13 at this commit: the controlled workflow runs on push, and the push needs owner
  authorization because the change is in `src/`.
- Windows P13 at this commit against the 20 % rule baseline `windows-p13-99800da.md`.
