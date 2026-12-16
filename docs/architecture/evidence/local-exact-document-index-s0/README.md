# SEC-2 S0 benchmark evidence (preserved)

These files are the scripts and raw results behind section 9 of the
[local exact document index contract](../../local-exact-document-index.md). They are kept so the S0
figures can be checked and the methodology repeated. They are **not product code**. Nothing imports
them, CI does not run them, and they are not the SEC-2 S1 implementation.

**After SEC-2 S5.** `bench.py` and `proto.py` import `src.documents.vector_store`, which S5 deleted
with chromadb. Rerun them from a checkout before S5 (for example `37ef209`) with that checkout's
lock. The recorded results are unchanged.

- **Code measured:** `ChromaDocumentStore` and `DocumentRetriever` from `main` at `3a44269`.
- **Date:** 2026-12-11.
- **Machine:** Windows 11, AMD64 Family 25 Model 80, 12 logical CPUs.
- **Software:** CPython 3.14.3, NumPy 2.5.3, SQLite 3.50.4, SQLCipher 4.12.0 community,
  chromadb 1.5.9.
- **Seed:** 20261211.
- **Data:** synthetic text and vectors only. No uploaded or private data was used.

## Files

| File | What it is |
|---|---|
| `proto.py` | Throwaway exact SQLite + NumPy store with the same call boundaries as `ChromaDocumentStore` |
| `bench.py` | Benchmark driver. Modes: `main` (warm, filtered, retriever, uncached, replacement, reset, expiry, threads), `cold`, `memory` |
| `eval_parity.py` | Runs the committed `evals/v1` retrieval cases on Chroma and on the prototype |
| `cipher_probe.py` | SQLCipher plaintext-exposure and failure-mode probe (canary text and vector bytes) |
| `main.json` | `bench.py main` results: all configurations, both backends, keyed and unkeyed |
| `cold_memory.json` | `bench.py cold` and `bench.py memory` results (10 cold processes; median of 3 memory runs) |
| `eval_parity.json` | `eval_parity.py` output (metrics and ranked lists per case) |
| `cipher_probe.json` | `cipher_probe.py` output (rerun 2026-12-12; see below) |
| `cipher_probe.stderr.log` | SQLCipher's own error lines from that run: page numbers only, no content |

## Commands used

Run from a directory with no `.env`, because chromadb reads one at import. `<repo>` is a checkout
of `3a44269`, and `<work>` is an empty scratch directory.

```text
python bench.py <repo> <work> main
python bench.py <repo> <work> cold <chroma|exact-sqlite|exact-sqlcipher> <index-dir> <dim> <chunks>
python bench.py <repo> <work> memory <chroma|exact-sqlite|exact-sqlcipher> <dim> <chunks>
python eval_parity.py <repo>
python cipher_probe.py
```

`BENCH_REPS` (default 300) and `COLD_REPS` (default 10) set the sample counts. The memory mode uses
Windows `K32GetProcessMemoryInfo`, so it runs on Windows only.

## Changes made when preserving

Applied mechanically so that the repository's `ruff check` and `ruff format` pass. None of these
changes what is measured:

- formatting by `ruff format`;
- two unused imports removed and imports sorted;
- one SQL string, one comment and two docstrings wrapped;
- one unused loop variable renamed to `_i`;
- a file-level `ruff: noqa: B023` in `bench.py`, with its reason. Each timing closure is defined
  and consumed inside the same loop iteration, so late binding cannot affect it.

## The SQLCipher probe rerun

The original 2026-12-11 run's results were read from the console. The file saved alongside them
held only SQLCipher's stderr lines, encoded as UTF-16, so it was not a usable record. On 2026-12-12
the probe alone was rerun unchanged, on the same machine and software, with stdout and stderr
saved separately. Every result matches contract section 9.5:

- no plaintext in the main file, `-wal`, `-shm` or `-journal`;
- `TEMP_STORE=2`;
- a backup to an unkeyed destination is refused;
- a wrong key, a missing key, stdlib on a keyed file, and a keyed open of a plaintext file all raise
  `DatabaseError`;
- a wrong-key write and `integrity_check` on a corrupt file raise `MemoryError`;
- `cipher_integrity_check` reports the HMAC failure on page 4;
- a truncated file fails.

No other script was rerun.

## Limits

The contract states the limits in section 9.6. In short:

- one machine, Windows and Python 3.14 only;
- a warm OS file cache;
- synthetic workloads;
- the prototype differs from the S1 design: it normalises at load, uses `synchronous=NORMAL`, and
  does no integrity check at open.

These figures are prototype measurements, not product claims. SEC-2 S3 replaces this procedure with
`python -m scripts.run_benchmarks --only document_index` (contract, section 10). After SEC-2 S5
removes chromadb, the Chroma side of these scripts can no longer run. The JSON files remain the
record.
