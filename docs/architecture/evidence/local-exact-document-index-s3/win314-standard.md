Benchmarks (standard, seed 20261006, 2026-12-14T01:42:34+00:00)

Environment: python=3.14.3, implementation=CPython, platform=Windows-11-10.0.26300-SP0, machine=AMD64, processor=AMD64 Family 25 Model 80 Stepping 0, AuthenticAMD, logical_cpus=12, pandas=3.0.6, numpy=2.5.3, scikit-learn=1.9.1, chromadb=1.5.9, commit=655cf4f

| Group | Case | Size | Median ms | Min ms | Max ms | ms/unit |
|---|---|---:|---:|---:|---:|---:|

Document index group (standard): python=3.14.3, platform=Windows-11-10.0.26300-SP0, machine=AMD64, processor=AMD64 Family 25 Model 80 Stepping 0, AuthenticAMD, logical_cpus=12, numpy=2.5.3, sqlite=3.50.4, sqlcipher=4.12.0 community, seed=20261213

| Check | Case | Value | Threshold | Verdict |
|---|---|---|---|---|
| P1 | sqlite/384/5000 | 3.611 | p95 <= 3.0 | MISS |
| P2 | sqlite/384/5000 | 3.589 | p95 <= 5 | pass |
| P3 | sqlite/384/5000 | 4.497 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite/384/5000 | 39.977 | p95 <= Chroma S0 36.9 | MISS |
| P5 | sqlite/384/5000 | 601.388 | p95 <= 500 | MISS |
| P6 | sqlite/384/5000 | 1261.699 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/384/5000 | 110.433 / 6.782 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/384/5000 | 12.652 ms; 796.4 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/384/5000 | 38.4 | <= Chroma S0 82.8 MB | pass |
| P10 | sqlite/384/5000 | 601.388 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/384/5000 | 166.563 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P1 | sqlite-keyed/384/5000 | 4.512 | p95 <= 3.0 | MISS |
| P2 | sqlite-keyed/384/5000 | 3.863 | p95 <= 5 | pass |
| P3 | sqlite-keyed/384/5000 | 3.994 | p95 <= 5 and <= Chroma S0 10.8 | pass |
| P4 | sqlite-keyed/384/5000 | 45.0 | p95 <= Chroma S0 36.9 | MISS |
| P5 | sqlite-keyed/384/5000 | 910.748 | p95 <= 1000 | pass |
| P6 | sqlite-keyed/384/5000 | 2113.702 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/384/5000 | 801.094 / 5.598 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/384/5000 | 12.557 ms; 819.5 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/384/5000 | 38.6 | <= Chroma S0 82.8 MB | pass |
| P10 | sqlite-keyed/384/5000 | 910.748 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/384/5000 | 122.58 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P12 | sqlite/384/1 indexes | 35.5 | <= ceiling 256 + P9 38.4 MB | pass |
| P12 | sqlite/384/8 indexes | 70.1 | <= ceiling 256 + P9 38.4 MB | pass |
| P12 | sqlite/384/32 indexes | 255.2 | <= ceiling 256 + P9 38.4 MB | pass |
| P1 | sqlite/1024/5000 | 5.002 | p95 <= 5.0 | MISS |
| P2 | sqlite/1024/5000 | 3.651 | p95 <= 5 | pass |
| P3 | sqlite/1024/5000 | 9.793 | p95 <= 5 and <= Chroma S0 14.7 | MISS |
| P4 | sqlite/1024/5000 | 44.916 | p95 <= Chroma S0 43.4 | MISS |
| P5 | sqlite/1024/5000 | 494.533 | p95 <= 500 | pass |
| P6 | sqlite/1024/5000 | 1325.862 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite/1024/5000 | 51.33 / 8.182 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite/1024/5000 | 16.011 ms; 692.8 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite/1024/5000 | 99.5 | <= Chroma S0 104.7 MB | pass |
| P10 | sqlite/1024/5000 | 494.533 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite/1024/5000 | 387.901 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P1 | sqlite-keyed/1024/5000 | 5.64 | p95 <= 5.0 | MISS |
| P2 | sqlite-keyed/1024/5000 | 6.156 | p95 <= 5 | MISS |
| P3 | sqlite-keyed/1024/5000 | 14.815 | p95 <= 5 and <= Chroma S0 14.7 | MISS |
| P4 | sqlite-keyed/1024/5000 | 66.257 | p95 <= Chroma S0 43.4 | MISS |
| P5 | sqlite-keyed/1024/5000 | 1203.375 | p95 <= 1000 | MISS |
| P6 | sqlite-keyed/1024/5000 | 2609.863 | p95 <= 3000 (gated keyed 1,024-d) | pass |
| P7 | sqlite-keyed/1024/5000 | 944.321 / 7.305 | reset <= 2000; expiry <= 1000 | pass |
| P8 | sqlite-keyed/1024/5000 | 14.688 ms; 725.2 q/s | 0 errors; p95 <= 25; >= 266 q/s | pass |
| P9 | sqlite-keyed/1024/5000 | 99.6 | <= Chroma S0 104.7 MB | pass |
| P10 | sqlite-keyed/1024/5000 | 1203.375 | max(P4, P5) p95 <= 2000 | pass |
| P13 | sqlite-keyed/1024/5000 | 338.805 ms; 0 errors; 0 mixed | 0 errors; 0 mixed; other-index p95 <= 25 | MISS |
| P12 | sqlite/1024/1 indexes | 98.1 | <= ceiling 256 + P9 99.5 MB | pass |
| P12 | sqlite/1024/8 indexes | 171.2 | <= ceiling 256 + P9 99.5 MB | pass |
| P12 | sqlite/1024/32 indexes | 279.8 | <= ceiling 256 + P9 99.5 MB | pass |
