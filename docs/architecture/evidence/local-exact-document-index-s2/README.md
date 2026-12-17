# SEC-2 S2 evidence: bounded profiling of P12 and P13

This folder holds the profiling the owner asked for at the S1 review (brief B1). It also records the two narrow optimisations that profiling justified (B2). Thresholds are unchanged (B3).

All figures here are indicative: one Windows machine, Python 3.14.3, synthetic data. S3 re-measures them on Windows and Linux with the repository benchmark group. The environment is recorded in `subprocess.json` (`env`): NumPy 2.5.3, SQLite 3.50.4, SQLCipher 4.12.0 community, 12 logical CPUs.

**Reproduce**
- Profiling: `python profile_s2.py <repo> <workdir> phases|p13 <experiment>|p12 <count> <variant>`.
- Threshold suite: `python ../local-exact-document-index-s1/bench_s1.py <repo> <workdir> orchestrate`, plus `main`.

## P12 (C2): many open indexes

The question was which categories make up the process peak at 32 maximum-size indexes.

**Categories at 32 × 384-d, before the change** (`profile_s2.py p12`):

| Category | Measured |
|---|---|
| Accounted vector cache | 236.2 MB (ceiling 256 MB) |
| Python and NumPy allocations (tracemalloc) | 236.6 MB current; 240.3 MB peak: temporary arrays and Python objects add ≈ 4 MB transient |
| Allocator retention after GC | none (current equals after-GC) |
| Concurrent population | not applicable: loads run one at a time under per-store locks; the transient above covers one load |
| **Opening 32 stores, no query** | **+81.6 MB ≈ 2.5 MB per connection**, not visible to tracemalloc |

**Cause.** The open-time integrity check scans the whole file, which fills SQLite's default 2 MiB page cache on every connection. That memory is native and sits outside the vector cache ceiling.

**Change.** Each store connection sets `PRAGMA cache_size = -256` (KiB).
- Open delta at 32 stores: 81.6 → 13.4 MB.
- Peak at 32 stores: 317.8 → 254.5 MB.
- The test `test_each_store_connection_caps_its_sqlite_page_cache` pins the cap; removing it fails the test.

**Threshold suite after the change** (`subprocess.json`, S1 benchmark method):

| Size | 1 index | 8 indexes | 32 indexes | Bound (ceiling + P9) | S1 at 32 | Verdict |
|---|---|---|---|---|---|---|
| 384-d | 36.1 | 67.9 | **254.6 MB** | 294.4 | 317.7 | **pass** |
| 1,024-d | 96.5 | 170.0 | 278.7 MB | 355.5 | 348.2 | pass |

The P12 measurement boundary was not changed: the bound is still stated against the process figure, so no revision is proposed. P9 is unchanged (38.4 / 38.6 MB at 384-d and 99.5 / 99.6 MB at 1,024-d).

**Cost.**
- Warm queries and cache loads are unchanged; ranking reads the vector cache.
- Keyed replacement is about 7–12% slower at 384-d under cProfile.
- P5 keyed 1,024-d is 922.9 ms (S1: 881) against the 1,000 ms threshold, so it passes with about 8% headroom.
- P6 is in the `main` figures below.

## P13 (C4): concurrency with replacement

The question was which components delay queries on *other* indexes while one index is replaced.

**Method.** `profile_s2.py p13`: 8 query threads over 4 indexes, 8 s each, one factor varied at a time. Experiment key:
- `none`: no writer.
- `writer-only`: index 0 is replaced but never queried.
- `reload-only`: index 0's cache entry is invalidated and reloaded, with no write.
- `full`: the C4 workload.
- `switch`: C4 with `sys.setswitchinterval(0.0005)`.
- `locktimed`: C4 with the global cache lock instrumented.
- `hog`: a pure-Python busy loop instead of the writer.

**Results.** Other-index p95 in ms, with samples in brackets:

| Experiment | Plaintext | Keyed |
|---|---|---|
| none | 21.1 (7,028) | 16.9 (8,252) |
| writer-only | 19.3 (6,656) | 19.9 (6,896) |
| reload-only | 12.3 (5,232) | 16.5 (3,920) |
| full | 18.1 / 19.4 / 25.0 (≈1,900) | 105.5 / 104.1 (≈830) |
| switch | 17.9 | **16.8** |
| locktimed | 22.7; cache-lock wait p95 0.00 ms (max 0.04), hold max 0.69 ms | — |
| hog 300 ms / 700 ms | 19.8 / 21.4 (max ≈ hog duration) | — |

**Attribution, category by category:**
- **Global cache lock:** excluded. Its wait and hold times are negligible.
- **SQLite/SQLCipher locking on other files:** excluded. A keyed writer that nobody queries leaves the other indexes at baseline.
- **The index's own path lock:** not a direct cause on other indexes, but it drives the pattern. A keyed replacement takes 1.2–1.7 s against C4's 0.5 s pause, so index 0's lock is held about 70% of the time. All 8 threads queue there; that is why the other-index sample count falls to about 830.
- **GIL:** contributes, but only in combination. A matched pure-Python hog does not raise p95, yet the shorter switch interval removes the keyed degradation. The delay therefore comes from interpreter scheduling during the burst after each replacement. In that burst one thread runs the cache reload while the released threads hit unrelated indexes.
- **Per-row serialisation and digest:** this is what holds the GIL in that window. The reload is about 75% Python per-row work: digest framing ≈ 0.22 s, JSON parse ≈ 0.09 s, and row checks, against `fetchmany` ≈ 0.10 s (`profile_s2.py phases`).
- **NumPy:** excluded. Warm queries take ≈ 1.7 ms.
- **Allocation and GC:** not observed.
- **Filesystem and transaction overhead:** replacement's SQLite `execute`/`executemany`/`COMMIT` takes about 0.58 s, inside the C library.

**Answer to "does replacement on one workspace delay unrelated workspaces?"** Yes, through the interpreter rather than through any shared lock.

**Change.** Each row's framed digest bytes are hashed in one `update`.
- The byte stream is identical. `test_the_stored_digest_matches_an_independent_framing` pins the digest against an independent field-by-field reference, and dropping one length prefix fails it.
- Cache load is about 7–8% faster.
- P13 does not materially change: keyed stays at about 102–108 ms in `profile_s2.py`.

**Threshold suite after both changes** (`subprocess.json`):
- Other-index p95 is **49.3 ms plaintext** and **57.2 ms keyed** (S1: 139.9 / 174.4), with 0 errors and 0 mixed results.
- **Still a miss.** Run-to-run variance is large on this machine.

**Not done, for S3 or an owner decision:**
- vectorised validation and decoding of a whole block;
- moving per-row work out of the interpreter;
- a process-wide switch interval, which is a deployment setting, not a library change;
- revisiting the C4 cadence.

C3 churn (reported, not gated): p50 195.7 ms, p95 220.0 ms, 0 errors, 67 evictions.

## S1 negative controls after the S2 store changes (`mutation_log.json`)

The S1 runner (`../local-exact-document-index-s1/mutate.py`) was re-run on a throwaway copy of the S2 tree, using the lock-matched interpreter.
- The baseline passes (44 tests).
- 21 of 22 mutations are killed. M7 survives as documented at S1: it is redundant with row validation, and M7c is the digest's own control.
- M17 (digest omits filename and metadata) was rewritten for the single-update framing. It is still killed.
- The new digest test adds one more control: dropping a length prefix fails it.

## P1–P8 after both changes (`main.json`, S1 benchmark `main` mode)

Columns are p95 in ms, plaintext / keyed. Chroma is the same run.

| P | 384-d | 1,024-d | Chroma 384 / 1,024 | Verdict |
|---|---|---|---|---|
| P1 | 2.0 / 2.5 | 4.4 / 4.8 | 8.2 / 8.0 | pass |
| P2 | 1.5 / 2.1 | 3.9 / 4.3 | 31.0 / 30.7 | pass |
| P3 | 2.6 / 3.0 | **7.0 / 9.4** | 8.2 / 11.4 | **miss at 1,024-d** (absolute 5 ms); below Chroma |
| P4 | 23.2 / 23.5 | 32.2 / 28.7 | 31.1 / 34.1 | pass in this run; S1's keyed 1,024-d miss was +1.7 ms |
| P6 | 875 / 1,283 | 1,327 / **2,047** | 21,919 / 22,323 | pass (≤ 3,000 keyed at 1,024-d) |
| P7 reset | 72 / 532 | 64 / 686 | 1,637 / 1,625 | pass |
| P8 p95; q/s | 16.5 / 17.7; 521 / 512 | **39.5 / 46.0; 277 / 269** | 54.4 / 63.4; 159 / 142 | **miss at 1,024-d**: p95, and throughput at 1.96× / 1.90× (needs 2×) |

**Was the page-cache cap responsible for the 1,024-d P6 and P8 movement against S1?** No. `ab_pagecache.py` compared 256 KiB against SQLite's 2,000 KiB default, interleaved, in two rounds, at 5,000 × 1,024:
- Keyed replacement median: 1,863–1,867 ms with the cap, 1,819–1,828 ms without (about +2–3%).
- Plaintext replacement median: 993–1,002 ms against 995–1,016 ms.
- 8 × 40 p95: 35.1–40.5 ms against 36.9–39.8 ms.
- Throughput: 288–291 against 290–293 q/s.

The movement is therefore run-to-run variance on this machine. S3 decides P8 and P3 on repeated runs.
