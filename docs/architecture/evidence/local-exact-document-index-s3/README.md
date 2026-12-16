# SEC-2 S3 evidence: performance, parity and negative controls

Evidence for the mandatory SEC-2 S3 owner checkpoint of
[ADR 0027](../../../adr/0027-local-exact-document-index.md) and its
[contract](../../local-exact-document-index.md). Nothing here is a CI gate, an approval or a
threshold change. Measurements are indicative (`docs/operations/benchmarks.md`). All of it is
AI-produced; no human review is recorded here.

**Status (2026-12-16): S3 is accepted** for production implementation `0e6485e`; see
[s3-acceptance-record.md](s3-acceptance-record.md). The paragraph below is the earlier status, kept as
history.

**Status at `1dfd211` (2026-12-15): S3 is not accepted.** On the Windows reference machine the
API's real path (array behind the embedding cache) still misses P13's 25 ms. The embedding-cache
change `ee32069` lowered it by about 21-22 ms in matched rounds (record section 11) but not below
the threshold; the remaining cost is mostly in the index writer (per-row metadata serialization and
the per-row write digest), which is not authorized for change. The uncached array path (MCP,
Streamlit) passes at 384-d and plaintext 1,024-d; keyed 1,024-d is unstable on this machine. On
Linux CI (one run per head) every row passed at `f926cde` except the cached keyed 1,024-d row
(27.8 ms). The separate technical review of the final implementation is recorded in section 12.
Start with [array-interface-2026-12-14.md](array-interface-2026-12-14.md).

| File | What it is |
|---|---|
| [array-interface-2026-12-14.md](array-interface-2026-12-14.md) | Current record: array-native interface, caller audit, workload decision, controlled Windows P13 matrix, Linux runs, keyed 1,024-d root-cause evidence, memory, suite, parity and mutation results |
| [windows-p13-99800da.md](windows-p13-99800da.md) | Windows development-platform baseline at `99800da` (P13 four rounds, P9 array paths); failures against the original contract, baseline for amendment A1's 20 % rule |
| [linux-controlled-3aa9b6a-bf20709.md](linux-controlled-3aa9b6a-bf20709.md) | Controlled Linux acceptance runs (amendment A1) at `3aa9b6a` and `bf20709`: P13 four rounds, P9 array paths, P1–P12 |
| [linux-controlled-b2aa0cd.md](linux-controlled-b2aa0cd.md) | Controlled Linux acceptance run on the P9 candidate: P13 every round < 25 ms, P9 1,024-d cached/bound 83.4-83.6 MiB, 58/58, P11 83 passed |
| [r4-bf20709.md](r4-bf20709.md), `r4-compare-bf20709-*.json` | R4 Windows/Linux distance comparison at `bf20709` (exported per platform, compared directly) |
| [r4-replay-f8af208.md](r4-replay-f8af208.md), `r4-*compare-f8af208-*.json` | R4 supplementary replay on committed identical inputs: the 8 excluded comparisons closed, verdict pass |
| [windows-p9-fused.md](windows-p9-fused.md) | Windows P9 after the fused array-path normalisation (A1-M remedy): 48 runs, zero exceedances, 1,024-d cached/bound about 86 MiB |
| [windows-p13-p9-candidate.md](windows-p13-p9-candidate.md) | Windows P13 on the fused-normalisation candidate against the `99800da` baseline (A1 20 % rule): no regression |
| [win-standard-p9-candidate.md](win-standard-p9-candidate.md) | Windows standard group (P1-P13 single round) on the P9 candidate: P9 and P12 pass; P3 1,024-d and P13 cached/list misses recorded |
| `p13-matrix-windows-ddbe3d0.json` | Raw controlled Windows P13 matrix (4 rotated rounds, list and array, plaintext and keyed, 384 and 1,024) |
| `p13-matrix-windows-49a0c49.json` | Raw controlled Windows P13 matrix after the cache change: list, array and array cached, 4 rounds |
| [`mutate_cache.py`](mutate_cache.py) | Embedding-cache negative controls C1-C8 (8 of 8 killed) |
| `mutation_log_cache-p9-fused.json` | C1-C8 re-run on the P9 candidate (cache code changed in `99800da`): 8 of 8 killed |
| [s3-acceptance-record.md](s3-acceptance-record.md) | S3 acceptance record: accepted production SHA `0e6485e`, document-index identity, CI runs, R6 on Linux, checkpoint correction |
| [s3-acceptance-packet.md](s3-acceptance-packet.md) | S3 owner acceptance packet: candidate, R1-R10, P1-P13, controls, review, limitations |
| `p13-matrix-cached-windows-17e1a3e.json` | Raw matched Windows P13 matrix, array against array cached (API path), 4 rotated rounds |
| `p13-keyed1024-ddbe3d0/` | Keyed 1,024-d stage diagnostic (list and array, GIL probe), one fine-instrumented round, and three isolated experiment scripts |
| [`mutate_s3.py`](mutate_s3.py) | S3 negative-control runner: S1 controls re-anchored, N1–N8, A1–A8, W1–W5b; run only in a disposable copy |
| `mutation_log_s3-ddbe3d0.json` | Its output at `ddbe3d0`: 38 of 39 killed, M7 survives by design |
| | M17 re-anchored to `_digest_block` after it survived the 2026-12-16 run: the S1 anchor `_digest_row` has had no production caller since `1ea1a26` |
| `mutation_log_s3-p9-fused.json` | Output on the fused-normalisation candidate: 43 of 44 killed (W3, W4 re-anchored, W5b added), M7 survives by design |
| [mutation-review.md](mutation-review.md) | Earlier S3 negative-control review (`96df1c3`) |
| [retrieval-parity.md](retrieval-parity.md) | R7/R8 evaluation parity (`b37c57f`); re-run at `ddbe3d0` with identical per-case precision |
| [p13-diagnostic-2026-12-14.md](p13-diagnostic-2026-12-14.md) | P13 causal diagnostic and the `62363b6` remedy |
| [windows-p13-ee911c4.md](windows-p13-ee911c4.md), `p13_ab_*.txt`, `p13_bisect.txt` | Earlier plaintext P13 comparisons and bisection |
| [linux312-ee911c4.md](linux312-ee911c4.md) | Linux standard matrix at `ee911c4` (before the P9 measurement correction) |
| [win314-standard.md](win314-standard.md), `win314-standard.json` | Windows standard benchmark at `655cf4f` |

Reproduction commands are in each record. The P13 diagnostic is
`python -m scripts.document_index_p13_diagnostic`; the benchmark group is
`python -m scripts.run_benchmarks --only document_index`, and its matrix runner is
`python -m scripts.document_index_benchmark <workdir> p13-matrix …`.
