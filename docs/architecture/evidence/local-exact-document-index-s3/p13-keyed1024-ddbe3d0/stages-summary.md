# P13 diagnostic timing (diagnostic only)

DIAGNOSTIC ONLY. Ablations are experiments, not fixes. Timings are valid only from a quiet machine on stable power; counts are load-independent.

| Round | Order | Case | Commit | Other p95 (ms) | n | >25 ms | Replaced p95 (ms) | Errors | Mixed | GC pauses (total ms) |
|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | 1 | list | ddbe3d0 | 287.692 | 498 | 57 | 1621.887 | 0 | 0 | 187.2 |
| 1 | 2 | array | ddbe3d0 | 24.81 | 662 | 33 | 1507.051 | 0 | 0 | 15.8 |
| 2 | 1 | array | ddbe3d0 | 20.991 | 630 | 30 | 1541.056 | 0 | 0 | 16.6 |
| 2 | 2 | list | ddbe3d0 | 278.128 | 513 | 48 | 1518.041 | 0 | 0 | 187.8 |

| Case | Rounds | Median p95 (ms) | Min | Max | Paired median vs base (ms) |
|---|---:|---:|---:|---:|---:|
| list | 2 | 282.91 | 278.128 | 287.692 | n/a |
| array | 2 | 22.901 | 20.991 | 24.81 | n/a |
