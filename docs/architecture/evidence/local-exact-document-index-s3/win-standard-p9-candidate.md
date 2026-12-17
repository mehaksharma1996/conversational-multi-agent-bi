# Windows standard document-index group on the P9 candidate

`python -m scripts.run_benchmarks --only document_index` at `5254fa7` (clean tree; production code identical to `3079a6e`), Windows 11, 2026-12-16. Single-round indicative run. Under amendment A1, P1-P8, P10 and P13 are binding on Linux and visible here; P9 and P12 are binding on both platforms and pass here. MISS rows are recorded as measured: P3 at 1,024-d (5.16 / 5.68 ms against 5 ms; it was 9.79 / 14.82 ms at `655cf4f`, `win314-standard.md`) and the known Windows P13 cached and list paths.

Output, verbatim:

```text
Benchmarks (standard, seed 20261006, 2026-12-16T02:29:06+00:00)

Environment: python=3.14.3, implementation=CPython, platform=Windows-11-10.0.26300-SP0, machine=AMD64, processor=AMD64 Family 25 Model 80 Stepping 0, AuthenticAMD, logical_cpus=12, pandas=3.0.6, numpy=2.5.3, scikit-learn=1.9.1, chromadb=1.5.9, commit=5254fa7

| Group | Case | Size | Median ms | Min ms | Max ms | ms/unit |
|---|---|---:|---:|---:|---:|---:|

Document index group (standard): python=3.14.3, platform=Windows-11-10.0.26300-SP0, machine=AMD64, processor=AMD64 Family 25 Model 80 Stepping 0, AuthenticAMD, logical_cpus=12, numpy=2.5.3, sqlite=3.50.4, sqlcipher=4.12.0 community, seed=20261213

| Check | Case | Value | Threshold | Verdict |
|---|---|---|---|---|
| P1 | sqlite/384/5000 | 1.702 | p95 <= 3.0 | pass |
| P2 | sqlite/384/5000 | 1.214 | p95 <= 5 | pass |
| P3 | sqlite/384/5000 | 2.038 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite/384/5000 | 21.207 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite/384/5000 | 259.263 | p95 <= 500 | pass |
| P6 | sqlite/384/5000 | 491.975 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/384/5000 | 48.33 / 4.192 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/384/5000 | 7.333 ms; 1409.2 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/384/5000 | 23.8 | <= Chroma S0 82.8 MB | pass |
| P10 | sqlite/384/5000 | 259.263 | max(P4, P5) p95 <= 2000 | pass |
| P13 (original list workload) | sqlite/384/5000 | 12.607 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P13 (array path: MCP, Streamlit) | sqlite/384/5000 | 15.103 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P13 (cached array path: API) | sqlite/384/5000 | 22.704 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P1 | sqlite-keyed/384/5000 | 1.991 | p95 <= 3.0 | pass |
| P2 | sqlite-keyed/384/5000 | 1.621 | p95 <= 5 | pass |
| P3 | sqlite-keyed/384/5000 | 2.535 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite-keyed/384/5000 | 21.025 | p95 <= Chroma S0 36.9 | pass |
| P5 | sqlite-keyed/384/5000 | 543.401 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/384/5000 | 1022.145 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/384/5000 | 410.585 / 4.007 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/384/5000 | 7.275 ms; 1412.5 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/384/5000 | 24.0 | <= Chroma S0 82.8 MB | pass |
| P10 | sqlite-keyed/384/5000 | 543.401 | max(P4, P5) p95 <= 2000 | pass |
| P13 (original list workload) | sqlite-keyed/384/5000 | 29.441 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P13 (array path: MCP, Streamlit) | sqlite-keyed/384/5000 | 17.006 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P13 (cached array path: API) | sqlite-keyed/384/5000 | 28.349 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P12 | sqlite/384/1 indexes | 20.1 | <= ceiling 256 + P9 23.8 MB | pass |
| P12 | sqlite/384/8 indexes | 69.7 | <= ceiling 256 + P9 23.8 MB | pass |
| P12 | sqlite/384/32 indexes | 256.0 | <= ceiling 256 + P9 23.8 MB | pass |
| P1 | sqlite/1024/5000 | 2.608 | p95 <= 5.0 | pass |
| P2 | sqlite/1024/5000 | 2.069 | p95 <= 5 | pass |
| P3 | sqlite/1024/5000 | 5.159 | p95 <= 5 and <= Chroma S0 14.7 | MISS |
| P4 | sqlite/1024/5000 | 23.67 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite/1024/5000 | 343.503 | p95 <= 500 | pass |
| P6 | sqlite/1024/5000 | 752.065 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/1024/5000 | 30.82 / 5.007 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/1024/5000 | 8.189 ms; 1200.9 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/1024/5000 | 60.5 | <= Chroma S0 104.7 MB | pass |
| P10 | sqlite/1024/5000 | 343.503 | max(P4, P5) p95 <= 2000 | pass |
| P13 (original list workload) | sqlite/1024/5000 | 36.019 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P13 (array path: MCP, Streamlit) | sqlite/1024/5000 | 15.734 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P13 (cached array path: API) | sqlite/1024/5000 | 25.092 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P1 | sqlite-keyed/1024/5000 | 3.086 | p95 <= 5.0 | pass |
| P2 | sqlite-keyed/1024/5000 | 2.693 | p95 <= 5 | pass |
| P3 | sqlite-keyed/1024/5000 | 5.682 | p95 <= 5 and <= Chroma S0 14.7 | MISS |
| P4 | sqlite-keyed/1024/5000 | 24.464 | p95 <= Chroma S0 43.4 | pass |
| P5 | sqlite-keyed/1024/5000 | 775.635 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/1024/5000 | 1494.85 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/1024/5000 | 596.153 / 4.505 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/1024/5000 | 8.812 ms; 1124.3 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/1024/5000 | 60.5 | <= Chroma S0 104.7 MB | pass |
| P10 | sqlite-keyed/1024/5000 | 775.635 | max(P4, P5) p95 <= 2000 | pass |
| P13 (original list workload) | sqlite-keyed/1024/5000 | 58.691 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P13 (array path: MCP, Streamlit) | sqlite-keyed/1024/5000 | 21.293 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | pass |
| P13 (cached array path: API) | sqlite-keyed/1024/5000 | 32.746 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P12 | sqlite/1024/1 indexes | 57.5 | <= ceiling 256 + P9 60.5 MB | pass |
| P12 | sqlite/1024/8 indexes | 171.0 | <= ceiling 256 + P9 60.5 MB | pass |
| P12 | sqlite/1024/32 indexes | 278.9 | <= ceiling 256 + P9 60.5 MB | pass |
```
