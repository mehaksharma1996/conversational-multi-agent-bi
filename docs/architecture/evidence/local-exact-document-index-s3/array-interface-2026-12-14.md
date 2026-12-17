# SEC-2 S3: array-native embedder interface and controlled P13 verification (2026-12-14)

Implementation record and evidence for the owner-approved array-native embedder-to-index
interface (#250, P13). Indicative measurements only (`docs/operations/benchmarks.md`); nothing here
is a CI gate, approves S3, or changes a threshold. AI-produced; not a human review.

## 1. What changed

| Commit | Change |
|---|---|
| `a8fcc20` | `ArrayTextEmbedder` interface, index array path, cache array storage, benchmark interfaces, 41 tests |
| `0cff234` | Test: the production composition (`SentenceTransformerEmbedder`, alone and behind `CachingTextEmbedder`) never calls `embed_texts` on the sqlite index |
| `6d155e7` | P13 diagnostic: `array-interface` ablation and `prepare.embed_arrays` stage |
| `ddbe3d0` | P9/P12 positive-control child and test; incremental `p13-matrix` (JSONL per child, optional replacement child) |
| `723e1f9` | This evidence folder |
| `17e1a3e` | Fixes from the separate technical review (section 10): cache refuses non-numeric list values as before, provider count message kept on the cached array path, matrix run id and missing-p95 handling, three-row P13 verdict |

**Interface** (`src/documents/embedding.py`). `ArrayTextEmbedder` extends `TextEmbedder`;
`embed_texts` stays mandatory, so list-only consumers are unchanged. An embedder opts in with the
literal `array_native = True` (so `MagicMock` doubles stay on lists) and `embed_array(texts)`.
`embedding_matrix` is the single enforcement point:

| Property | Rule |
|---|---|
| Type | exactly `numpy.ndarray`; subclasses, masked arrays and lists are refused |
| Shape | two-dimensional, one row per input text (count mismatch refused with the list path's message) |
| Dtype | IEEE float16, float32 or float64, either byte order (each widens to float64 exactly); integer, bool, complex, object and platform `longdouble` wider than 8 bytes are refused |
| Contiguity, ownership, mutability | any accepted; the result is copied at once into an owned, C-contiguous, native-order array, so later mutation of the returned buffer, from any thread, cannot reach validated, stored or cached data |
| Lifetime and thread safety | the index holds only its copy; the embedder may reuse its buffer after `embed_array` returns |
| Values | finiteness, width, dimension range and normalisation are checked by the same `normalize_rows` and width checks as the list path |

**Index** (`src/documents/sqlite_index.py`). The list path is unchanged, including the single-call
normalisation kept by `62363b6`. The array path feeds the same `normalize_rows`, row building,
digest, atomic write, generation and cache logic. For the same numbers, stored rows and
non-volatile header fields are byte-identical and rankings identical (tested at 384 and 1,024
dimensions, float16/32/64, plaintext and keyed). The digest function is unchanged; it covers the
per-file `index_id` and timestamps, so two files' digests differ by design and each verifies on
reopen.

**Embedding cache** (`src/documents/embedding_cache.py`). Entries are read-only float64 arrays
instead of float tuples (same values; smaller). `CachingTextEmbedder` is array-native exactly when
its inner embedder is, so a list-only inner embedder is never converted per batch.

## 2. Caller audit

| Caller | Embedder | Path after `a8fcc20` |
|---|---|---|
| API | `SentenceTransformerEmbedder` behind `CachingTextEmbedder` (`apps/api/main.py` always creates the cache; `feature_routes.py` and `rehydration.py` always pass tenant and workspace, so `packages/retrieval/service.py` always wraps) | array, through the cache (`array-cached` workload) |
| MCP | `SentenceTransformerEmbedder` | array |
| Streamlit (developer only) | `SentenceTransformerEmbedder` | array |
| Offline evaluation (`packages/evaluation`), eval scripts, `run_benchmarks` PDF cases | `HashingEmbedder` (pure Python lists) | list (unchanged); converting its lists per batch would re-introduce the sliced conversion `62363b6` removed |
| Chroma and pgvector stores | any | list via `embed_texts` (unchanged; their APIs take lists) |
| Test doubles (`LookupEmbedder`, `MagicMock`, e2e fakes) | lists | list |

The remaining list-path production-adjacent user is the 1,024-d evaluation embedder. Its cost is
dominated by Python hashing, not by the conversion.

## 3. Acceptance workload (contract section 10)

Contract text: "**Workload.** The section 9 workloads, rebuilt as a committed benchmark case in
S3." Section 9.1 defines the workloads by text, vectors, dimensions, sizes and seed ("1,024-d with
the evaluation `HashingEmbedder` … 384-d (production dimension) with seeded random unit vectors"),
and C4 by cadence ("8 query threads over 4 indexes while another thread replaces one index every
500 ms"). Neither fixes the embedder's return type, so carrying the same vectors as arrays is not a
contract change. The owner approved the array path as the primary P13 workload on 2026-12-14 and
the original list workload is kept as regression evidence. The standard benchmark group reports
both as separate rows, never merged.

Benchmark interfaces (`scripts/document_index_benchmark.py`): `list` (original, float64 Python
lists), `production-list` (float32 rows via `.tolist()`, the pre-amendment production path),
`array` (the same float32 rows via `embed_array`), `array-cached` (`array` behind
`CachingTextEmbedder`). Vectors, sizes, seed and cadence are identical; embedding cost stays a
lookup.

## 4. Controlled Windows P13 matrix

Command (lock-consistent environment, Python 3.14.3, NumPy 2.5.3, SQLCipher 4.12.0 community;
Windows 11 10.0.26300, AMD Family 25 Model 80, 12 logical CPUs; AC power):

```text
python -m scripts.document_index_benchmark <workdir> p13-matrix 4 8 384,1024 sqlite,sqlite-keyed list,array no-replace
```

Commit `ddbe3d0`, 2026-12-14 21:30–21:48 UTC, four rounds, each case a fresh child process in an
order rotated by one case per round. Raw: [`p13-matrix-windows-ddbe3d0.json`](p13-matrix-windows-ddbe3d0.json).

| Other-index p95 (ms), median of 4 rounds [per round] | List (original) | Array (MCP, Streamlit) |
|---|---|---|
| Plaintext 384 | 13.3 [13.2, 12.8, 13.3, 81.7] pass | 13.3 [13.6, 13.0, 12.8, 14.2] pass |
| Keyed 384 | 83.9 [84.3, 82.3, 83.5, 89.7] **fail** | 15.5 [14.4, 15.8, 19.5, 15.2] pass |
| Plaintext 1,024 | 102.6 [96.8, 96.8, 108.4, 153.5] **fail** | 15.6 [15.9, 14.3, 15.2, 19.7] pass |
| Keyed 1,024 | 205.8 [105.2, 117.7, 323.9, 294.0] **fail** | 50.3 [44.3, 30.4, 95.9, 56.4] **fail** |

Every case: 0 errors, 0 mixed-generation results.

**Conditions and disturbance.** CPU load 3–14 % before the start. Other Codex and Claude processes
were present and near idle; they could not be paused by this session, so the machine is not
claimed fully quiet. Round 4 shows interference (plaintext 384 list completed 3 replacements
against 8 in rounds 1–3). An earlier 64-case run (adding `production-list` and `array-cached`) was
stopped after about 11 cases because each child rebuilds the workload (about 4.5 h projected); its
results were held in memory and lost, which is why the matrix now writes JSONL per child. During
that aborted run the benchmark file was edited additively (a new mode only); no result from that run
is used.

### 4b. API path: array behind the embedding cache

The API always embeds through `CachingTextEmbedder` (section 2), so its real P13 workload is
`array-cached`, which the section 4 matrix did not cover (separate review, finding 1). Matched
matrix, same environment, commit `17e1a3e`, 2026-12-15 02:20–02:37 UTC, four rotated rounds, CPU
4–6 % before the start, other agent sessions present and idle:

```text
python -m scripts.document_index_benchmark <workdir> p13-matrix 4 8 384,1024 sqlite,sqlite-keyed array,array-cached no-replace
```

Raw: [`p13-matrix-cached-windows-17e1a3e.json`](p13-matrix-cached-windows-17e1a3e.json).

| Other-index p95 (ms), median of 4 rounds [per round] | Array (MCP, Streamlit) | Array cached (API) |
|---|---|---|
| Plaintext 384 | 12.9 [13.4, 13.0, 12.7, 12.6] pass | 30.3 [29.2, 32.6, 24.1, 31.4] **fail** |
| Keyed 384 | 18.3 [18.5, 18.1, 15.6, 20.7] pass | 55.3 [63.8, 57.9, 52.7, 52.4] **fail** |
| Plaintext 1,024 | 15.1 [14.9, 15.0, 15.3, 15.1] pass | 19.9 [19.6, 20.6, 20.0, 19.7] pass |
| Keyed 1,024 | 21.1 [31.7, 18.6, 23.6, 18.7] pass | 22.4 [24.3, 22.3, 22.4, 21.5] pass |

Every case: 0 errors, 0 mixed-generation results. Replacements per window, array / cached:
8 / 8 (one round 7), 5 / 5, 7 / 5, 4 / 4.

- **The API path fails P13 at the production dimension (384) on this machine**, plaintext and
  keyed, in all four rounds. This is a new finding against the API workload; the MCP and
  Streamlit array path passes.
- Keyed 1,024-d on the uncached array path passes in this run (21.1 ms) where section 4 gave
  50.3 ms; the case is highly variable (section 6) and neither run is quieter by a recorded measure.
- Cost of the cache, isolated (5,000 rows, best of 5, single thread): plain `embed_array` 3.8 ms
  (384) / 8.7 ms (1,024); all-hit cached `embed_array` 34.2 / 44.5 ms, of which per-text SHA-256
  is about 15 ms; all-miss 77 / 126 ms; one-text query 12–14 µs. The cached path therefore adds
  about 30–35 ms of fine-grained, GIL-holding Python per replacement (per-row hashing, lock,
  lookup and row copy).
- **Working explanation, not proven**: the same GIL contention as section 6, with the cache's
  per-row Python as the extra work. It does not explain why 384-d is worse than 1,024-d with the
  cache; that ordering is unexplained. No fix is applied; candidates (owner decision): hash and
  look up in bulk under one lock acquisition, build the matrix with one `np.stack`, or skip the
  cache lookup for replacement batches whose texts are already indexed.

## 5. Linux CI (indicative; 4-CPU runner, Python 3.12.16)

| Run | Head | P13 list / array (ms): plain 384, keyed 384, plain 1,024, keyed 1,024 |
|---|---|---|
| 49380390478 | `d65e73d` | list only: 10.1, 11.8, 15.8, 17.7 |
| 49392402575 | `a8fcc20` | list 14.5, 15.3, 21.7, **41.2**; array 14.5, 15.3, 17.4, 20.7 |
| 49395927456 | `6d155e7` | list 15.4, 16.2, 18.5, **43.8**; array 14.1, 15.1, 16.8, 19.9 |
| 49453032311 | `f926cde` | list 15.5, 16.0, 19.5, 21.8; array 14.7, 15.1, 17.4, 19.6; array cached (API, before `ee32069`) 17.4, 22.9, 23.4, **27.8** |

All other P1–P12 rows pass in all four runs (at `f926cde`: P9 39.1 / 99.0 MB; P12 6.0 / 68.6 / 254.8 and 19.6 / 172.6 / 281.2 MB). The positive-control test passed in the `f926cde` quality jobs (assertions only; values not logged). One run per head; CI variability applies.

## 6. Keyed 1,024-d (array path): root-cause evidence

Data: [`p13-keyed1024-ddbe3d0/`](p13-keyed1024-ddbe3d0/) (stage diagnostic, two rounds, GIL
probe; one fine-instrumented round; three isolated experiments).

- **Replacement**: about 1.4 s. Write transaction about 1.2 s (SQLCipher `DELETE` 430 ms,
  `INSERT` batch 520 ms, `COMMIT` 200 ms); `prepare` about 200 ms (array path) against about 420 ms
  (list path).
- **Diagnostic P13**: array 21.0 and 24.8 ms (list 278 and 288 ms) in the same rounds; the
  matrix gave 30–96 ms, so the case sits on the threshold with high variance.
- **Slow queries, ~430 ms (about 6 per run)**: the first query on each of indexes 1–3 inside the
  measured window pays a cold keyed load (reload about 350–450 ms) and a second thread waits for it.
  The benchmark has no warm-up before the window. This is P5-type cold-open cost counted inside P13.
  The workload was not changed; whether P13 should start from warm indexes is an owner question.
- **Slow queries, ~100–140 ms (about 12–17 per run)**: other-index queries stall inside their own
  native SQLCipher calls (`_read_meta`, `_fetch_rows` up to 106–107 ms) while index 0's keyed write
  runs; the GIL probe shows ≤ 1 ms lateness during the SQL statements themselves.
- **Excluded causes**:
  - library-wide SQLCipher contention: an isolated keyed writer on one file does not slow keyed
    reads on another (max 0.5 ms; `sqlc_contention.py`; `cipher_memory_security` is 0);
  - a single long GIL hold in the array path: every NumPy operation of normalisation holds it
    ≤ 3 ms at 5,000 × 1,024; the old list conversion held it 574 ms (`gil_ops.py`).
- **Real-store pair** (`store_pair.py`, warm other indexes, nobody reading the replaced index):
  p95 5.1 ms (1 reader) and 15.0 ms (6 readers), with about one 140 ms stall per replacement.
- **Working explanation, not proven**: GIL convoying among 9 runnable threads, amplified by the
  Python-level work of keyed reloads of index 0 and the cold first loads. Not fully isolated.

No fix is applied. Candidates (each an owner decision): a warm-up before the P13 window; less
Python work in keyed reload; moving the row loop and digest framing out of the interpreter.

## 7. Memory (P9 and P12)

- Linux CI, corrected measurement (`de945c1`), three runs: P9 384-d 39.2 / 39.2 / 39.2 MB
  (keyed 39.1); P9 1,024-d 100.1 / 100.0 / 100.0 MB against 104.7 MB (4.6 MB headroom, stable to
  0.1 MB); P12 384-d 5.4–6.3 / 68.7–68.8 / 254.8–255.0 MB and 1,024-d 19.6 / 172.4–173.6 /
  280.5–281.5 MB at 1 / 8 / 32 indexes: it grows with index count. All pass.
- Positive control (`ddbe3d0`, `memory-control`): 64 MiB allocated natively after the baseline
  and freed before the peak read is reported as 64.0 MB (NumPy), 75.9 MB (stdlib SQLite page
  cache) and 77.5 MB (SQLCipher keyed page cache) on Windows. The test also runs on Linux, where it
  asserts `VmHWM`, a successful `clear_refs` reset and no inherited parent peak (256 MiB ballast);
  the Linux result needs a CI run of `ddbe3d0`.
- P9 is measured with the list workload; an array-path P9 figure is not yet produced.
- Windows limitation: `PeakWorkingSetSize` cannot be reset, so on Windows a child's peak includes
  its own setup (workload build, imports) before the baseline. Windows P9/P12 figures are therefore
  upper bounds; the Linux `clear_refs` measurement is the one compared with the thresholds.

## 8. Correctness, parity and suite

- **Full suite**, lock-consistent environment (`requirements.lock`, 161/161 pins exact,
  `pip check` clean, kaleido 1.5.2), commit `ddbe3d0`, clean tree: 5,709 passed, 25 skipped,
  0 failed (22 min 20 s). `tests/test_report_chart_serialization.py`: 6/6 passed.
- **Evaluation parity (R7/R8)** at `ddbe3d0`, `python -m scripts.run_evaluations --index-backend
  chroma|sqlite`: 85/85 on both, gates passed against the frozen baseline, no baseline change.
  Per-case precision identical to [retrieval-parity.md](retrieval-parity.md) (aggregate precision
  0.6, recall 1.0, MRR 0.8).
- **Mutations** at `ddbe3d0` ([`mutate_s3.py`](mutate_s3.py),
  [`mutation_log_s3-ddbe3d0.json`](mutation_log_s3-ddbe3d0.json)), run in a disposable detached
  worktree: baseline 105 passed, 1 skipped; 38 of 39 controls killed. M7 survives as in S1 and
  S3 (the digest covers the row count; M7b and M7c show both checks matter). M3, M5b, M11 and M15
  are re-anchored to the S3 code; M17 is killed by the independent framing test; N2b is the
  rejected partition selection; A1–A8 cover the array interface.

## 9. Not done

- P13 on the API path (`array-cached`) fails on Windows in every configuration after the cache
  change (section 11); on Linux it failed keyed 1,024-d before it (section 5).
- Keyed 1,024-d P13 on the uncached array path is variable: fail in sections 4 and 11, pass in 4b.
- Linux figures after the cache change (needs a push of `ee32069` and later).
- Python 3.12 on Windows: covered by CI quality jobs only, no local benchmark.
- Array-path P9 and a measured cached-path memory figure.
- `mutate_s3.py` re-run after the cache change; a direct R4 cross-platform distance comparison.
- Owner decisions: writer-side Python work (section 11), warm-up methodology (section 6).

## 10. Separate technical review (contract section 16)

A fresh read-only session reviewed `a8fcc20`..`723e1f9` (AI review, not a human review). Nothing
blocking. Findings and disposition:

| # | Finding | Disposition |
|---|---|---|
| 1 | The API's real path (`array-cached`) was not in the controlled matrix | Measured, section 4b: it fails P13 at 384-d |
| 2 | `EmbeddingVectorCache.put` turned `None` into NaN instead of refusing non-numeric values | Fixed in `17e1a3e` (list values go through `float()` as before; nested lists raise `TypeError`, two-dimensional arrays `ValueError`) |
| 3 | A short inner array on the cached path reported the index's count message, not the provider's | Fixed in `17e1a3e` (`count_error` parameter) |
| 4 | The matrix summary failed on a missing p95 and its JSONL had no run id | Fixed in `17e1a3e` |
| 5 | Windows peak working set cannot be reset, so setup is included | Documented, section 7 |

## 11. Embedding-cache optimization for the API path (`ee32069`, owner-authorized 2026-12-14)

**Why it was slow.** The P13 workload rotates 8 generations of 5,000 distinct texts while the
cache holds 10,000 entries (`embedding_cache_max_entries`), so in steady state every cached
replacement misses on all 5,000 texts and evicts 5,000 entries. The per-text loop did, per text: a
SHA-256, a locked lookup, a float64 copy, a locked store with eviction, a second locked lookup and a
row-by-row copy into the result. Single-threaded stage profile at `f926cde` (5,000 texts, best of 7,
lock venv):

| Stage | 384-d (ms) | 1,024-d (ms) |
|---|---:|---:|
| SHA-256 of UTF-8 text | 14.0 | 14.5 |
| Key tuples | 0.7 | 0.8 |
| 5,000 locked lookups (one acquisition each) | 3.1 | 3.3 |
| of which lock acquire/release alone | 1.0 | 1.0 |
| Inner `embed_array` + `embedding_matrix` | 8.2 | 13.6 |
| Per-row float64 copies for storage | 14.2 | 18.3 |
| 5,000 stores into an empty cache | 21.0 | 24.9 |
| Row-by-row result assembly | 10.0 | 21.6 |
| **All-miss, steady state (full cache, evicting)** | **76.6** | **95.9** |
| All-hit | 33.1 | 42.7 |
| Uncached `embed_array` | 4.8 | 8.6 |

Locking itself was cheap; copies and per-text Python work were not.

**Change.** `CachingTextEmbedder` now resolves each call in bulk: identical texts are hashed once;
lookups and stores take the lock once per `LOCK_BATCH_KEYS = 512` keys (a whole batch under one
acquisition would make every query's single lookup wait for milliseconds); misses go to the inner
embedder in one call; each vector is stored as its own immutable native-float64 `bytes` (one C-level
call creates them; no entry shares a buffer, so the entry bound still bounds memory); the result is
built with one copy into a private `bytearray` (or, when every text was a distinct miss, the
float64 matrix `embedding_matrix` already copied for this call: the widened copy for float16/32
providers, the validated copy itself for float64). Unchanged: key `(tenant, workspace, model identity, SHA-256)`, scope and
workspace purge, the entry bound and LRU order (repeated texts refresh recency by last occurrence,
exactly as one lookup per text did), returned values (float64 widening is exact), validation through
`embedding_matrix`, `float()` semantics on the list path, observer counts, error messages. A failed
provider call now stores nothing (previously the list path could store the vectors before a
malformed one).

**After** (same profile, `ee32069`/`1dfd211`): all-miss steady state 41.5 ms (384-d) and 60.4 ms
(1,024-d); in batches of 64 as the index calls it, 34.5 and 41.8 ms; all-hit 26.2 and 35.5 ms. What
remains is inherent to keeping the cache's guarantees: SHA-256 (about 14 ms; hashlib holds the GIL
below 2 KiB per input) and per-entry copies (9-28 ms, memory bandwidth).

**Tests.** `tests/test_embedding_cache_batched.py` (48 cases) compares every call against a copy of
the per-text algorithm (results, output order, inner calls, observer counts, exact LRU order, stored
values) for all-miss, all-hit, mixed, duplicates, duplicate-hit recency and in-call eviction, on the
list and array paths, at cache sizes 3/5/100, and randomised over lock batches 1/2/3/512; plus
scope isolation (model, tenant, workspace, purge), concurrent callers with a small evicting cache,
caller and provider buffer mutation, provider failure, list/array agreement, the bound when one call
exceeds it, and a cached/new width disagreement. Focused run (lock venv): 110 passed, 1 skipped,
twice. Negative controls [`mutate_cache.py`](mutate_cache.py): 8 of 8 killed (recency by first
occurrence, a key dropped at a lock-batch boundary, no LRU refresh on hit, key without workspace,
one eviction per batch, fast path ignoring duplicates, hits counted per distinct text, entries sharing
the batch buffer); log [`mutation_log_cache.json`](mutation_log_cache.json) at `f905952`. A further
manual control (`embedding_matrix` returning a view instead of a copy) fails
`test_the_fast_path_never_returns_a_float64_providers_reused_buffer`.

**Controlled Windows P13 matrix at `49a0c49`** (cache change plus diagnostic tooling; 2026-12-15
03:32-03:58 UTC; 4 rotated rounds; AC power; CPU 9 % before the start; other Claude and Codex
sessions present and idle; a comment-only edit to `embedding_cache.py`, committed afterwards as
`1dfd211`, was made during the run). Raw:
[`p13-matrix-windows-49a0c49.json`](p13-matrix-windows-49a0c49.json).

| Other-index p95 (ms), median [rounds] | List (original) | Array (MCP, Streamlit) | Array cached (API) |
|---|---|---|---|
| Plaintext 384 | 17.1 [14.8, 12.6, 68.6, 19.3] | 16.1 [13.9, 13.0, 18.2, 18.9] pass | 25.9 [27.7, 24.0, 23.9, 40.1] **fail** |
| Keyed 384 | 83.0 [83.4, 82.6, 82.1, 93.3] **fail** | 16.2 [16.9, 14.9, 15.4, 22.6] pass | 34.6 [35.4, 33.5, 33.8, 51.6] **fail** |
| Plaintext 1,024 | 98.3 [98.9, 18.1, 97.8, 123.1] **fail** | 16.5 [17.8, 15.2, 14.9, 21.5] pass | 29.3 [37.7, 24.2, 25.0, 33.5] **fail** |
| Keyed 1,024 | 201.6 [120.6, 98.2, 317.7, 282.7] **fail** | 70.0 [21.4, 38.3, 111.0, 101.8] **fail** | 68.3 [63.6, 51.3, 73.1, 111.6] **fail** |

0 errors and 0 mixed-generation results in all 48 cases. This run was noisier than section 4b
(rounds 3 and 4 are high across interfaces, and the uncached array paths measured 16 ms where 4b
measured 13-15 ms), so it is not compared with 4b directly; the matched comparison below is.

**Matched before/after (the acceptance-independent comparison).** `scripts.document_index_p13_diagnostic run`, 384-d,
`array-cached-interface` workload, 4 rotated rounds, each case a fresh process with `src` exported
from its commit (`before` = `f926cde`, `after` = `1dfd211`), 2026-12-15 07:45-07:55 UTC, AC power,
CPU 6 % before the start. DIAGNOSTIC ONLY: stage wrappers add overhead, so absolute values are
higher than the benchmark's and are not P13 evidence. `after-nometa` adds the existing
`preserialised-metadata` ablation (canonical metadata JSON answered from a table built in setup),
to size one writer-side cost; it is not a proposed change. Raw: `work/sprint3/matched-cache-*`
(local and git-ignored, like the other diagnostic outputs; the summary is reproduced here).

| Other-index p95 (ms) | before [rounds] | after [rounds] | after-nometa [rounds] |
|---|---|---|---|
| Plaintext 384 | 52.9 [55.4, 54.3, 48.9, 51.5] | 32.2 [34.2, 23.9, 33.4, 31.0] | 32.1 [32.9, 37.1, 31.3, 30.1] |
| Keyed 384 | 71.0 [64.2, 83.3, 75.2, 66.7] | 48.7 [47.7, 45.5, 57.8, 49.7] | 34.3 [34.1, 34.5, 33.9, 34.7] |

0 errors and 0 mixed results. The cache change lowers the API path's p95 by about 21-22 ms in
matched rounds, in every round. It does not reach parity with the uncached path. On the keyed path,
removing per-row metadata serialization in the writer lowers it by a further 14 ms.

**Why 384-d was worse than 1,024-d with the cache (diagnostic, `f926cde`, 2 rounds each,
`--gil-probe`; `work/sprint3/diag-cached-*`):** at 384-d the cached writer keeps almost the
uncached replacement rate (7-8 per 8 s window), so its extra GIL-holding work lands directly on
queries (cached embedding stage 113-129 ms wall per replacement against 29 ms uncached; queries
overlapping it p95 about 300 ms). At 1,024-d the cached writer is itself slowed by contention
(cached embedding stage 540-616 ms; replacement 1.16-1.24 s against 0.67 s), so only 5 replacements
fit in the window against 7, fewer disruptive replacement/reload events occur, and the p95 stays
lower (21.3-22.6 ms against 16.7-17.5 ms uncached). The matrices' replacement counts agree (384-d
8/8; 1,024-d 7/5). It is a property of the closed-loop workload, not of the dimension.

**Remaining Python in the writer (not changed; not authorized).** The same diagnostic attributes,
per replacement, about 113 ms (uncached) to 200-240 ms (cached, contended) to the `_prepare` row
loop (`canonical_metadata` JSON per row, `tobytes`, tuple building) and about 45 ms to the per-row
write digest (`_digest_row`, while `_digest_block` already produces the identical bytes
column-wise for the reader). These are larger than the cache's remaining cost and are the next
candidates (owner decision; see the README status).

**Encrypted reload (investigated; no change made).** Keyed 1,024-d reload at `ddbe3d0` (fine
instrumentation, `p13-keyed1024-ddbe3d0/fine-r1-1-array.json`): about 371 ms per reload, of which
`_validate_block` is about 100 ms (`_digest_block` 58 ms, mostly hashing with the GIL released;
`_metadata_matches` 12 ms; type checks, `frombuffer`, finiteness and norms the rest) and about 270 ms
is the SQLCipher fetch (decryption in `sqlite3_step` with the GIL released, plus the module's
per-row tuple creation). The reload was already column-wise in S3; no remaining Python step is large
enough to justify a change that touches integrity verification, so none was made. The ~100-140 ms
native stalls of other indexes' `_read_meta`/`_fetch_rows` while index 0's keyed write runs (section 6)
remain unexplained.

## 12. Separate technical review of the final implementation (contract section 16)

A fresh read-only session reviewed `f926cde..73a1232` on 2026-12-15 (AI review, not a human review).
Nothing blocking. It confirmed against `f926cde`: identical deduplication, recency, hit/miss counts
and store order; eviction equivalence across lock batches; row-byte creation (contiguity, byte
order, zero width); private, writable results and immutable stored vectors; width-mismatch refusal;
stricter failure handling; no stored text; no other caller depending on the old stored type; test
count 48; the matrix medians and the matched arithmetic; no overstatement. Findings and disposition:

| # | Finding | Disposition |
|---|---|---|
| 1 | README cited a review section that did not exist | This section |
| 2 | README cited Linux `f926cde` figures absent from the record; section 9 contradicted it | Section 5 row and section 9 updated |
| 3 | The fast path's privacy was only true because `embedding_matrix` copies, and no test pinned it | `f905952`: float64 reused-buffer test (fails under a no-copy control) and a comment at the fast path |
| 4 | Matched raw data and the cache-control result were not reproducible from the repository | Raw data stated as local only; `mutation_log_cache.json` committed |
| 5 | Cache key built in two places | `f905952`: only `_key` builds it |
| 6 | "The validated matrix itself" was inexact for float16/32 providers | Section 11 wording corrected |
| 7 | `_put_many` may exceed the bound by up to 511 entries inside one lock hold | Kept: not observable (`entry_count` takes the lock); final contents and order equal per-put eviction |
| 8 | Non-`str` input now fails with `TypeError` and equal non-`str` values merge | Kept: only input that already violates `list[str]` |

Full suite in the lock venv at `73a1232` (clean tree): 5,759 passed, 25 skipped, 0 failed
(20 min 24 s). `f905952` changes only the key helper call, a comment and tests (focused 111 passed,
1 skipped).

Evaluation parity (R7/R8) at `f905952`, lock venv, `python -m scripts.run_evaluations` and
`--index-backend sqlite`: 85/85 on both, gates passed against the frozen baseline (unchanged). Per-case
`precision_at_k` identical on both backends (1/3, 1/3, 1/3, 1, refused, 1); aggregate precision 0.6,
recall 1.0, MRR 0.8 on both, as at `ddbe3d0`.
