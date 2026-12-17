# R4 supplementary replay at `f8af208`: the eight excluded comparisons closed

`r4-bf20709.md` compared 11,036 Windows and Linux distances on identical inputs and found 0
violations. It excluded 8 results because rows 373 and 842 of the frozen `r1-1024-streamed` fixture
generate last-bit-different values on Windows and Linux: NumPy's normal sampler uses the platform
`log`/`exp` for rare tail values. The excluded results are `c-id-842` under queries `q6` and `q11`,
for both backends, on each side. That original report and its comparison files are unchanged.
Indicative, AI-produced record, not a human review.

## Method

- `tests/fixtures/document_index_r4_replay_1024.json` holds the exact Windows values of the two rows:
  dtype `<f8`, shape `[2, 1024]`, values SHA-256 `d92028a0e46ddd710d406f97200a0a8ce397fed923cc2140461da370f7ac408b`.
  It also records the Windows fixture identity
  `f56250a84b075487a378d2486e47cf9e643fe7c525cfc069b8a5df54a9a91066` and the differing Linux identity
  `e67c3cb1ab22cccdd700cd18cba600ad6b13ed711220456c6a435b2b058788ef`.
- `tests/test_document_index_r4_replay.py` regenerates the frozen fixture and overwrites the two rows
  with those values. It then asserts the Windows identity, so every platform indexes byte-identical
  inputs, and exports distances in the R4 schema. The frozen fixture, its generator, the main export
  and the 2τ tolerance are unchanged.
- `scripts/document_index_r4_compare.py` compares the exports with the same rules as the main R4
  comparison. It requires a clean tree, the same τ, identical fixture identity, R1 on each side,
  |a − b| ≤ 2τ, and one-sided members only within near ties.

## Exports (commit `f8af208`, clean trees)

| Export | Platform | Python | SHA-256 (prefix) |
|---|---|---|---|
| `r4-replay-windows-py3.14.json` (local) | Windows 11 10.0.26300 | 3.14.3 | `10a24355d2cd5c03` |
| `r4-replay-linux-py3.14.json` (CI run 49703046464) | Linux 7.0.0-1020-azure | 3.14.10 | `4c53d71ae0b06261` |
| `r4-replay-linux-py3.12.json` (CI run 49703046464) | Linux 7.0.0-1020-azure | 3.12.16 | `ffb5360cfbd9daa2` |

The first CI export, at `8941854`, recorded `worktree_clean: false`, because the export directory was
inside the checkout. Every distance in it agreed: 1,040 compared, 0 distance violations. `f8af208`
moves the exports under `runner.temp`, a CI-only change, and the comparison below uses its exports.

## Result

| Comparison | Distances compared | Excluded | Violations | Max store difference | Max reference difference | Verdict |
|---|---|---|---|---|---|---|
| Replay, Windows 3.14 vs Linux 3.14 | 1,040 | 0 | 0 | 5.96e-8 | 0.0 | `pass` |
| Replay, Windows 3.14 vs Linux 3.12 | 1,040 | 0 | 0 | 0.0 | 0.0 | `pass` |
| Main, Windows 3.14 vs Linux 3.14 (same commit) | 11,036 | 8 | 0 | 1.79e-7 | 0.0 | `pass_on_identical_inputs` |
| Main, Windows 3.14 vs Linux 3.12 (same commit) | 11,036 | 8 | 0 | 0.0 | 0.0 | `pass_on_identical_inputs` |

The 4 formerly excluded results per side (`c-id-842` × `q6`, `q11` × `sqlite`, `sqlite-keyed`) are
present on both platforms with identical rank, bit-identical reference distance and a store
difference of 0.0. Together with the main comparison, every R4 result on the frozen fixtures has now
been compared on identical inputs within 2τ.

Raw outputs: `r4-replay-compare-f8af208-win314-linux314.json`,
`r4-replay-compare-f8af208-win314-linux312.json`, `r4-compare-f8af208-win314-linux314.json` and
`r4-compare-f8af208-win314-linux312.json`.

## Fixture-generation limitation (separate from R4)

The same seed does not yield bit-identical normal samples on every platform. NumPy draws the rare
tail values of its normal sampler through the C library's `log`/`exp`, whose last bits differ
between the Windows and Linux runtimes. This affects test-fixture generation only. The index stores
and compares the float32 vectors it is given and never generates random data. Any future
cross-platform evidence built on generated fixtures should either commit the inputs or compare
per-input hashes, as the R4 export now does.

## Reproduce

```bash
DOCUMENT_INDEX_R4_EXPORT=<dir> python -m scripts.run_pytest --target tests/test_document_index_r4_export.py --target tests/test_document_index_r4_replay.py
python -m scripts.document_index_r4_compare <dir-win>/r4-replay-windows-py3.14.json <dir-linux>/r4-replay-linux-py3.14.json --output compare.json
```
