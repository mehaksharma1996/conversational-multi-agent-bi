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

All other P1–P12 rows pass in all three runs. One run per head; CI variability applies.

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

- P13 on the API path (`array-cached`) fails at 384-d, plaintext and keyed (section 4b).
- Keyed 1,024-d P13 on the uncached array path is variable: fail in section 4, pass in section 4b.
- Linux figures for `array-cached` (the standard group reports it from `17e1a3e`; needs a push).
- Python 3.12 on Windows: covered by CI quality jobs only, no local benchmark.
- Linux run of the positive control (needs a push of `ddbe3d0`).
- Owner decisions listed in section 6 (warm-up, keyed reload work).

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
