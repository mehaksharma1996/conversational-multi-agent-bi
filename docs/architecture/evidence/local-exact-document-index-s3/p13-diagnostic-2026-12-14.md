# P13 causal diagnostic and remedy (2026-12-14)

**Status: S3 not accepted.** The remedy restores P13 for plaintext 384-d only. Plaintext 1,024-d
and both keyed configurations still miss 25 ms on this machine. AI-run diagnostic; no human review.

## Method

- Windows 11 26300, Ryzen 5 7530U (12 logical), 16 GB, Balanced plan, **AC power at 100%**, no
  other test, build or agent process running. CPython 3.14.3, default 5 ms switch interval.
- `python -m scripts.document_index_p13_diagnostic run` (added in 6960954): each case exports its
  revision with `git archive`, applies named ablations in a fresh child, and runs the benchmark
  C4/P13 workload (seed 20261213, 8 readers over 4 indexes, index 0 replaced with a 500 ms pause,
  5,000 chunks, 8 s window). **Four rounds per configuration, cyclically rotated order.**
- Ablations are diagnostic only: `locked` forces the S1/S2 locked path, `graft-*` takes one
  function from base 655cf4f, `single-slice` removes normalisation slicing, `ndarray-embeddings`
  makes the workload embedder return float64 arrays instead of Python lists.
- P8 was measured with the same exports (`p8` subcommand): 8 threads x 40 queries, 5 repetitions
  per case, 4 rounds.
- Every run reported 0 errors and 0 mixed-generation results.

## Causal decomposition (plaintext 384-d, median of 4 paired p95, ms)

| Case | Round set A | Round set B |
|---|---:|---:|
| base 655cf4f | 11.8 | 10.5 |
| candidate b59f4b3 | 29.9 | 25.1 |
| candidate, locked | 21.4 | |
| candidate, locked, base kernel + select | 16.8 | |
| base with S3 normalisation slicing | 16.8 | |
| base with 3 extra GIL yields per query | 11.0 | |
| candidate with gc.freeze | 33.8 | |
| candidate without slicing (unlocked) | | 15.9 |
| candidate without slicing, locked | | 16.2 |
| ... plus base `einsum` kernel | | 14.6 |
| ... plus base stable-sort `_select` | | 10.6 |

Conclusions: (1) normalisation slicing, added in S3 to bound the writer's GIL hold, raised the
other-index p95: spreading the hold reached more queries; (2) partition selection added ~5 ms;
(3) with slicing removed, unlocked scoring costs nothing for P13 (16.2 vs 15.9); (4) GC and simple
yields are not causes. Remedy 62363b6 restores single-call normalisation and the stable sort.

## P8 with the same exports (median of 4 rounds x 5 repetitions)

| Case | 1,024-d p95 / q/s | 384-d p95 / q/s |
|---|---|---|
| base 655cf4f | 30.0 ms / 318 (fails p95) | 13.7 ms / 618 |
| candidate b59f4b3 | 8.2 ms / 1,166 | 7.2 ms / 1,442 |
| remedy (no slicing + stable sort) | 8.2 ms / 1,225 | 7.4 ms / 1,427 |

## P13 verification of 62363b6 (median p95 of 4 rounds, ms; limit 25)

| Configuration | base 655cf4f | candidate b59f4b3 | remedy 62363b6 |
|---|---:|---:|---:|
| plaintext 384-d | 12.0 | 28.8 | **12.9 (12.3-13.9)** |
| plaintext 1,024-d | 17.2 | 87.8 | 94.6 |
| keyed 384-d | 34.8 (15.0-80.2) | 49.4 | 81.2 |
| keyed 1,024-d | 100.4 | 111.6 | 104.1 |

Keyed P13 misses for **base as well** on this machine; it is not an S3 regression alone and needs
its own attribution (not done).

## Plaintext 1,024-d: the writer's list-to-array conversion

At 1,024-d `normalize_rows` converts 5,000 x 1,024 Python floats in one call (~300 ms holding the
GIL). In base and remedy alike ~5% of other-index queries overlap it and exceed 25 ms, so p95 sits on
that boundary (base 57-67 over-limit queries, remedy 72-79, of ~1,400). The production embedder
calls `.tolist()` on a NumPy array (`src/documents/embedding.py`) and the index converts it back.

| Case (plaintext 1,024-d) | Median p95 | Range | Over-limit queries |
|---|---:|---:|---|
| base | 14.1 | 13.3-16.7 | 57-67 |
| remedy | 95.6 | 94.5-97.6 | 72-79 |
| base, ndarray embeddings | 12.3 | 10.9-14.5 | 42-53 |
| remedy, ndarray embeddings | **14.3** | 13.9-14.4 | 39-43 |

Removing the round trip restores 1,024-d plaintext P13 in this ablation. Making it real changes the
embedder-to-index interface (and the benchmark workload that defines P13), so it is an owner
decision, not implemented.

## Not established

- Linux and Python 3.12 figures for 62363b6 (needs a push and CI).
- Keyed P13 attribution; whether keyed misses reproduce on Linux CI (S3 Linux keyed 384-d was 13.4).
- Full `document_index` matrix, R1-R10, full suite and evaluations after 62363b6.

Raw results: git-ignored `work/sprint3/p13-*` and `work/sprint3/p8-*`.
