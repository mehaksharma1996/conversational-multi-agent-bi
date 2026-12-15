"""SEC-2 S3 P13 diagnostic harness. DIAGNOSTIC ONLY: never a gate, never a production change.

P13 (contract section 10) is "other-index query p95 <= 25 ms while index 0 is replaced every
500 ms". On the Windows reference machine the matched base 655cf4f measured 22.0 / 22.8 ms and the
S3 candidate 57.3 / 51.1 ms in the same rounds. This tool locates that difference. It changes no
code under ``src/``: every revision is exported read-only with ``git archive`` into a temporary
directory, imported in a fresh child process, and instrumented there by wrapping functions.

Subcommands::

    # Phase 2 timing (quiet machine, AC power, nothing else running), >= 4 rotated rounds:
    python -m scripts.document_index_p13_diagnostic run --base 655cf4f --candidate HEAD \
        --rounds 4 --out work/p13-phase2

    # Load-independent counts (allocations, GC collections, SQLite statements) per stage:
    python -m scripts.document_index_p13_diagnostic counts --base 655cf4f --candidate HEAD \
        --out work/p13-counts

    # P8 trade-off for the same cases (8 threads x 40 queries on one index, repeated):
    python -m scripts.document_index_p13_diagnostic p8 --dim 1024 --rounds 4 --out work/p8

    # Re-render a results directory:
    python -m scripts.document_index_p13_diagnostic summarise work/p13-phase2

Cases are ``label=revision[:ablation+ablation...]`` where revision is ``base``, ``candidate`` or
any commit. The default case set is in ``DEFAULT_CASES``. Ablations (``ABLATIONS``) are
diagnostic experiments applied only inside the child process; none is a proposed fix. Timings
from ``counts`` and from any loaded machine are not evidence for P13.

Every round runs every case once, in a cyclically rotated order (round r starts at case r), each
in a fresh process and a fresh temporary directory, with the identical workload: the benchmark's
``child_concurrency`` workload (seed 20261213, 8 readers over 4 indexes, a 500 ms pause after
each replacement of index 0). The workload code is always this tree's
``scripts/document_index_benchmark.py``; only ``src`` and ``packages`` come from the revision.
"""

from __future__ import annotations

import argparse
import bisect
import gc
import io
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterable, Sequence
from importlib import metadata
from pathlib import Path
from time import perf_counter
from types import ModuleType
from typing import Any

from scripts.offline_execution import (
    REPO_ROOT,
    ensure_offline_module,
    invocation_path,
    run_offline_python,
)

if __name__ == "__main__":
    ensure_offline_module("scripts.document_index_p13_diagnostic")

EXPORT_PATHS = ("src", "packages", "config")
DEFAULT_BASE = "655cf4f"
DEFAULT_CANDIDATE = "HEAD"
DEFAULT_CASES = (
    "base=base",
    "candidate=candidate",
    "candidate-locked=candidate:locked",
    "candidate-base-ranking=candidate:locked+graft-select+graft-kernel",
    "base-equal-slices=base:slices-65536",
    "candidate-gc-frozen=candidate:gc-freeze",
)
P13_LIMIT_MS = 25.0
DIAGNOSTIC_NOTE = (
    "DIAGNOSTIC ONLY. Ablations are experiments, not fixes. Timings are valid only from a quiet "
    "machine on stable power; counts are load-independent."
)

# Every ablation: (description, applies to).
ABLATIONS: dict[str, str] = {
    "locked": "force the S1/S2 locked query path (_query_unlocked_scoring returns None)",
    "graft-select": "use the graft revision's _select (base: full stable argsort)",
    "graft-kernel": "use the graft revision's score_rows (base: einsum)",
    "graft-validate": "use the graft revision's _validate_block (base: per-row S1 validator)",
    "slices-N": "normalise N values per NumPy call in both revisions (base wrapped to slice)",
    "single-slice": "normalise all rows in one NumPy call in both revisions",
    "gc-off": "gc.disable() for the measured window (diagnosis only: memory grows unbounded)",
    "gc-freeze": "gc.freeze() after workload setup (setup objects leave the collected heap)",
    "preserialised-metadata": "canonical_metadata answered from a table built during setup",
    "ndarray-embeddings": "the embedder returns float64 ndarrays instead of Python float lists",
    "array-interface": "the production array path: float32 rows through embed_array (a8fcc20)",
    "array-cached-interface": "the API path: 'array' behind CachingTextEmbedder (default cache)",
    "extra-yields-K": "K time.sleep(0) GIL releases inside every measured reader query",
    "no-index0-readers": "readers query only indexes 1-3 (no reload or lock wait on index 0)",
    "switch-interval-US": "sys.setswitchinterval(US microseconds) (diagnosis only, never a fix)",
}


# --- revision export ----------


def _git(*args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, check=True
    )
    return completed.stdout.strip()


def export_revision(revision: str, destination: Path) -> dict[str, str]:
    """Extract ``src``, ``packages`` and ``config`` at ``revision``; the worktree is untouched."""
    commit = _git("rev-parse", "--verify", f"{revision}^{{commit}}")
    paths = [path for path in EXPORT_PATHS if _git("ls-tree", "--name-only", commit, path)]
    archive = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", commit, *paths],
        capture_output=True,
        check=True,
    ).stdout
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")
    return {
        "revision": revision,
        "commit": commit,
        "sqlite_index_blob": _git("rev-parse", f"{commit}:src/documents/sqlite_index.py"),
    }


# --- cases and rotation ----------


def parse_case(text: str) -> dict[str, Any]:
    label, _, rest = text.partition("=")
    if not label or not rest:
        raise ValueError(f"Case {text!r} must be label=revision[:ablation+...].")
    revision, _, ablations = rest.partition(":")
    names = [name for name in ablations.split("+") if name]
    for name in names:
        if _ablation_key(name) not in ABLATIONS:
            raise ValueError(f"Unknown ablation {name!r}.")
    return {"label": label, "revision": revision, "ablations": names}


def _ablation_key(name: str) -> str:
    for prefix in ("slices-", "extra-yields-", "switch-interval-"):
        if name.startswith(prefix):
            suffix = name.removeprefix(prefix)
            if not suffix.isdigit() or int(suffix) < 1:
                raise ValueError(f"Ablation {name!r} needs a positive integer.")
            return prefix + {"slices-": "N", "extra-yields-": "K", "switch-interval-": "US"}[prefix]
    return name


def rotated_order(labels: Sequence[str], round_index: int) -> list[str]:
    """Round r runs the cases starting at case r mod n (a cyclic Latin square over rounds)."""
    shift = round_index % len(labels)
    return [*labels[shift:], *labels[:shift]]


# --- interval statistics (pure, unit-tested) ----------


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank on the sorted values, the same rule as the benchmark's ``percentiles``."""
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return round(ordered[index], 3)


class IntervalSet:
    """Closed intervals answering "does [start, end] intersect any of them?" in O(log n)."""

    def __init__(self, intervals: Iterable[tuple[float, float]]) -> None:
        ordered = sorted(intervals)
        self.starts = [low for low, _ in ordered]
        self.max_end: list[float] = []
        running = float("-inf")
        for _, high in ordered:
            running = max(running, high)
            self.max_end.append(running)

    def overlaps(self, start: float, end: float) -> bool:
        count = bisect.bisect_right(self.starts, end)
        return count > 0 and self.max_end[count - 1] >= start


def overlaps(start: float, end: float, intervals: Sequence[tuple[float, float]]) -> bool:
    """True when [start, end] intersects any interval (closed bounds)."""
    return IntervalSet(intervals).overlaps(start, end)


def summarise_latencies(values: Sequence[float]) -> dict[str, Any]:
    return {
        "n": len(values),
        "p50": percentile(values, 0.5),
        "p95": percentile(values, 0.95),
        "p99": percentile(values, 0.99),
        "max": round(max(values), 3) if values else None,
        "over_limit": sum(1 for value in values if value > P13_LIMIT_MS),
    }


def attribute_queries(
    queries: Sequence[tuple[float, float]],
    stage_intervals: dict[str, list[tuple[float, float]]],
) -> dict[str, dict[str, Any]]:
    """Latency of queries overlapping each stage (a query may count under several stages)."""
    sorted_stages = {name: IntervalSet(spans) for name, spans in stage_intervals.items()}
    table: dict[str, dict[str, Any]] = {}
    unattributed: list[float] = []
    for start, end in queries:
        latency = (end - start) * 1_000
        hit = False
        for name, spans in sorted_stages.items():
            if spans.overlaps(start, end):
                table.setdefault(name, {"latencies": []})["latencies"].append(latency)
                hit = True
        if not hit:
            unattributed.append(latency)
    result = {name: summarise_latencies(data["latencies"]) for name, data in table.items()}
    result["(no instrumented stage)"] = summarise_latencies(unattributed)
    return result


# --- child: instrumentation ----------


class Recorder:
    """Thread-attributed stage intervals and GC pauses, appended without locks (GIL-atomic)."""

    def __init__(self) -> None:
        self.events: list[tuple[int, str, float, float]] = []
        self.gc_events: list[tuple[int, int, float, float, int]] = []
        self._gc_open: dict[int, tuple[float, int]] = {}
        self.originals: list[tuple[Any, str, Any]] = []

    def wrap(self, owner: Any, name: str, stage: str) -> bool:
        import inspect

        if not hasattr(owner, name):
            return False
        static = inspect.getattr_static(owner, name)
        original = getattr(owner, name)
        events = self.events

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            started = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                events.append((threading.get_ident(), stage, started, perf_counter()))

        replacement: Any = staticmethod(wrapper) if isinstance(static, staticmethod) else wrapper
        self.originals.append((owner, name, static))
        setattr(owner, name, replacement)
        return True

    def gc_callback(self, phase: str, info: dict[str, Any]) -> None:
        ident = threading.get_ident()
        now = perf_counter()
        if phase == "start":
            self._gc_open[ident] = (now, int(info.get("generation", -1)))
        else:
            opened = self._gc_open.pop(ident, None)
            if opened is not None:
                collected = int(info.get("collected", 0))
                self.gc_events.append((ident, opened[1], opened[0], now, collected))


class _TimedConnection:
    """Forwards to a SQLite connection, timing ``execute``/``executemany`` by SQL verb."""

    def __init__(self, inner: Any, events: list[tuple[int, str, float, float]]) -> None:
        self._inner = inner
        self._events = events

    def _timed(self, method: str, sql: str, *args: Any) -> Any:
        verb = sql.split(None, 1)[0].lower() if sql.strip() else "?"
        started = perf_counter()
        try:
            return getattr(self._inner, method)(sql, *args)
        finally:
            stage = f"write.sql.{verb}" + (".many" if method == "executemany" else "")
            self._events.append((threading.get_ident(), stage, started, perf_counter()))

    def execute(self, sql: str, *args: Any) -> Any:
        return self._timed("execute", sql, *args)

    def executemany(self, sql: str, *args: Any) -> Any:
        return self._timed("executemany", sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


WRITER_STAGES = (
    ("SqliteDocumentStore", "replace_chunks", "replace"),
    ("SqliteDocumentStore", "_prepare", "prepare"),
    ("SqliteDocumentStore", "_write", "write.transaction"),
    ("SqliteDocumentStore", "_write_rows", "write.rows"),
    ("SqliteDocumentStore", "_commit", "write.commit"),
    ("VectorCache", "invalidate_path", "cache.invalidate"),
    (None, "normalize_rows", "prepare.normalise"),
    (None, "_embed_arrays", "prepare.embed_arrays"),
    (None, "_digest_start", "write.digest_start"),
)
RELOAD_STAGES = (
    ("SqliteDocumentStore", "_load", "reload"),
    ("SqliteDocumentStore", "_scan", "reload.scan"),
    (None, "_validate_block", "reload.validate_block"),
    (None, "_metadata_matches", "reload.metadata_matches"),
    (None, "_digest_block", "reload.digest_block"),
)
FINE_STAGES = (
    (None, "canonical_metadata", "prepare.canonical_metadata"),
    (None, "_metadata_block", "prepare.metadata_block"),
    (None, "_digest_row", "digest_row (writer; base reload too)"),
    ("SqliteDocumentStore", "_read_meta", "query.read_meta"),
    ("SqliteDocumentStore", "_fetch_rows", "query.fetch_rows"),
    (None, "score_rows", "query.score"),
    (None, "_select", "query.select"),
)


def instrument(module: ModuleType, recorder: Recorder, *, fine: bool) -> list[str]:
    wrapped: list[str] = []
    stages = WRITER_STAGES + RELOAD_STAGES + (FINE_STAGES if fine else ())
    for owner_name, name, stage in stages:
        owner = module if owner_name is None else getattr(module, owner_name)
        if recorder.wrap(owner, name, stage):
            wrapped.append(stage)
    store_class = module.SqliteDocumentStore
    timed_rows = store_class._write_rows  # the wrapper installed above

    def write_rows_with_timed_sql(connection: Any, meta: Any, rows: Any) -> None:
        timed_rows(_TimedConnection(connection, recorder.events), meta, rows)

    store_class._write_rows = staticmethod(write_rows_with_timed_sql)
    return wrapped


# --- child: ablations ----------


def _sliced_normalise(module: ModuleType, original: Callable[..., Any], values: int | None) -> None:
    import numpy as np

    def normalise(vectors: Any) -> Any:
        rows = list(vectors) if not hasattr(vectors, "shape") else vectors
        if values is None or not len(rows):
            return original(rows)
        width = len(rows[0])
        step = max(1, values // max(1, width))
        if len(rows) <= step:
            return original(rows)
        return np.concatenate(
            [original(rows[start : start + step]) for start in range(0, len(rows), step)]
        )

    setattr(module, "normalize_rows", normalise)  # noqa: B010 - ModuleType attribute


def apply_ablations(
    names: Sequence[str],
    module: ModuleType,
    graft: ModuleType | None,
    context: dict[str, Any],
) -> dict[str, str]:
    """Apply diagnostic ablations inside this child only; returns what each one did."""
    applied: dict[str, str] = {}
    for name in names:
        key = _ablation_key(name)
        if key == "locked":
            store_class = module.SqliteDocumentStore
            if hasattr(store_class, "_query_unlocked_scoring"):
                store_class._query_unlocked_scoring = lambda self, *args, **kwargs: None
                applied[name] = "applied"
            else:
                applied[name] = "not applicable: revision has only the locked path"
        elif key.startswith("graft-"):
            target = {
                "graft-select": "_select",
                "graft-kernel": "score_rows",
                "graft-validate": "_validate_block",
            }[key]
            if graft is None:
                raise ValueError("graft ablations need --graft-revision")
            setattr(module, target, getattr(graft, target))
            applied[name] = f"{target} from {context['graft_commit']}"
        elif key in ("slices-N", "single-slice"):
            values = None if key == "single-slice" else int(name.removeprefix("slices-"))
            if hasattr(module, "NORMALIZE_SLICE_VALUES"):
                setattr(module, "NORMALIZE_SLICE_VALUES", values or 2**62)  # noqa: B010
            _sliced_normalise(module, getattr(module, "normalize_rows"), values)  # noqa: B009
            applied[name] = f"normalise slice values = {values or 'all rows'}"
        elif key == "gc-off":
            context["gc_off"] = True
            applied[name] = "gc disabled during the measured window"
        elif key == "gc-freeze":
            context["gc_freeze"] = True
            applied[name] = "gc.freeze() after setup"
        elif key == "preserialised-metadata":
            context["preserialise"] = True
            applied[name] = "canonical_metadata memoised from setup"
        elif key == "array-interface":
            context["array_interface"] = "array"
            applied[name] = "benchmark interface 'array' (embed_array, float32 rows)"
        elif key == "array-cached-interface":
            context["array_interface"] = "array-cached"
            applied[name] = "benchmark interface 'array-cached' (API path, embedding cache)"
        elif key == "ndarray-embeddings":
            context["ndarray_embeddings"] = True
            applied[name] = "embedder table holds float64 ndarrays"
        elif key == "extra-yields-K":
            context["extra_yields"] = int(name.removeprefix("extra-yields-"))
            applied[name] = f"{context['extra_yields']} sleep(0) per measured query"
        elif key == "no-index0-readers":
            context["no_index0"] = True
            applied[name] = "readers skip index 0"
        elif key == "switch-interval-US":
            seconds = int(name.removeprefix("switch-interval-")) / 1_000_000
            context["switch_interval"] = seconds
            applied[name] = f"sys.setswitchinterval({seconds}) DIAGNOSTIC ONLY"
    return applied


def _load_module_from(path: Path, name: str) -> ModuleType:
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[name] = loaded
    spec.loader.exec_module(loaded)
    return loaded


def _child_imports(spec: dict[str, Any]) -> tuple[ModuleType, ModuleType, ModuleType | None]:
    """Import the revision's ``src`` (first on sys.path) and this tree's workload driver."""
    source_root = str(Path(spec["source_root"]).resolve())
    if any(name == "src" or name.startswith("src.") for name in sys.modules):
        raise RuntimeError("src was imported before the revision path was set")
    sys.path.insert(0, source_root)
    import importlib

    module = importlib.import_module("src.documents.sqlite_index")
    if not str(Path(module.__file__ or "").resolve()).startswith(source_root):
        raise RuntimeError("the revision's sqlite_index was not the one imported")
    bench = importlib.import_module("scripts.document_index_benchmark")
    graft = None
    if spec.get("graft_root"):
        graft = _load_module_from(
            Path(spec["graft_root"]) / "src" / "documents" / "sqlite_index.py",
            "_p13_graft_sqlite_index",
        )
    return module, bench, graft


def _build_generations(bench: ModuleType, count: int, embedder: Any) -> list[list[Any]]:
    from src.documents.chunker import DocumentChunk

    generations = []
    for generation in range(8):
        generations.append(
            [
                DocumentChunk(
                    id=f"g{generation}-{chunk.id}",
                    text=chunk.text,
                    metadata={**chunk.metadata, "generation": generation},
                )
                for chunk in bench.make_chunks(count, bench.SEED + generation)
            ]
        )
        for chunk in generations[-1]:
            if chunk.text not in embedder.table:
                embedder.table[chunk.text] = embedder.fallback(chunk.text)
    return generations


def _prepare_context(
    module: ModuleType, embedder: Any, generations: list[list[Any]], context: dict[str, Any]
) -> None:
    if context.get("ndarray_embeddings"):
        import numpy as np

        for text, vector in list(embedder.table.items()):
            embedder.table[text] = np.asarray(vector, dtype=np.float64)
    if context.get("preserialise"):
        original = getattr(module, "canonical_metadata")  # noqa: B009 - ModuleType attribute
        table = {
            tuple(sorted(chunk.metadata.items())): original(dict(chunk.metadata))
            for generation in generations
            for chunk in generation
        }

        def memoised(value: Any) -> str:
            found = table.get(tuple(sorted(value.items())))
            return found if found is not None else str(original(value))

        setattr(module, "canonical_metadata", memoised)  # noqa: B010 - ModuleType attribute
        if hasattr(module, "_metadata_block"):

            def memoised_block(records: Any) -> Any:
                return map(memoised, records)

            setattr(module, "_metadata_block", memoised_block)  # noqa: B010 - ModuleType attribute


def _environment() -> dict[str, Any]:
    def version(package: str) -> str:
        try:
            return metadata.version(package)
        except metadata.PackageNotFoundError:
            return "unavailable"

    power: dict[str, Any] = {}
    if sys.platform == "win32":
        import ctypes

        class _Power(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = _Power()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            power = {"ac_line": status.ACLineStatus, "battery_percent": status.BatteryLifePercent}
    elif hasattr(os, "getloadavg"):
        power = {"loadavg": os.getloadavg()}
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "logical_cpus": os.cpu_count(),
        "numpy": version("numpy"),
        "switch_interval_s": sys.getswitchinterval(),
        "gc_threshold": gc.get_threshold(),
        "power_or_load": power,
        "blas_env": {
            name: os.environ[name]
            for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
            if name in os.environ
        },
    }


def child_timing(spec: dict[str, Any]) -> dict[str, Any]:
    """The benchmark's C4/P13 workload with thread-attributed stage, GC and probe intervals."""
    module, bench, graft = _child_imports(spec)
    context: dict[str, Any] = {"graft_commit": spec.get("graft_commit")}
    applied = apply_ablations(spec["ablations"], module, graft, context)
    backend, dim, count = spec["backend"], spec["dim"], spec["count"]
    workdir = Path(spec["workdir"])
    _, embedder, _ = bench.workload(dim, count)
    generations = _build_generations(bench, count, embedder)
    _prepare_context(module, embedder, generations, context)
    if context.get("array_interface"):
        embedder = bench.interface_embedder(embedder, context["array_interface"])
    recorder = Recorder()
    wrapped = instrument(module, recorder, fine=spec.get("fine", False))
    if context.get("array_interface") == "array-cached" and recorder.wrap(
        type(embedder), "embed_array", "embed.cached (writer and queries)"
    ):
        wrapped.append("embed.cached (writer and queries)")
    cache = module.VectorCache(bench.DEFAULT_CEILING_MB)
    writers, readers = [], []
    for index in range(4):
        path = workdir / f"p13-{backend}-{dim}-{index}-{os.getpid()}" / "index.sqlite3"
        writer = bench.open_store(backend, path, embedder, cache)
        writer.replace_chunks(generations[0])
        writers.append(writer)
        readers.append(bench.open_store(backend, path, embedder, cache))
    recorder.events.clear()
    gc.collect()
    if context.get("gc_freeze"):
        gc.freeze()
    stop = threading.Event()
    queries: list[tuple[int, int, float, float, int]] = []  # thread, index, start, end, ok
    mixed = {"count": 0}
    mixed_lock = threading.Lock()
    yields = int(context.get("extra_yields", 0))
    indexes = (1, 2, 3) if context.get("no_index0") else (0, 1, 2, 3)
    probe: list[tuple[float, float]] = []

    def query_loop(thread: int) -> None:
        step = 0
        while not stop.is_set():
            index = indexes[(thread + step) % len(indexes)]
            started = perf_counter()
            ok = 1
            try:
                for _ in range(yields):
                    time.sleep(0)
                rows = readers[index].query(bench.QUESTIONS[step % len(bench.QUESTIONS)], top_k=12)
            except bench.DocumentIndexError:
                ok, rows = 0, []
            ended = perf_counter()
            queries.append((thread, index, started, ended, ok))
            if len({chunk.metadata["generation"] for chunk in rows}) > 1:
                with mixed_lock:
                    mixed["count"] += 1
            step += 1

    writer_ident: dict[str, int] = {}

    def replace_loop() -> None:
        writer_ident["id"] = threading.get_ident()
        generation = 1
        while not stop.is_set():
            writers[0].replace_chunks(generations[generation % len(generations)])
            generation += 1
            time.sleep(0.5)

    def probe_loop() -> None:
        while not stop.is_set():
            target = perf_counter() + 0.001
            time.sleep(0.001)
            now = perf_counter()
            probe.append((target, now - target))

    gc.callbacks.append(recorder.gc_callback)
    previous_interval = sys.getswitchinterval()
    if context.get("switch_interval"):
        sys.setswitchinterval(context["switch_interval"])
    if context.get("gc_off"):
        gc.disable()
    threads = [threading.Thread(target=query_loop, args=(thread,)) for thread in range(8)]
    threads.append(threading.Thread(target=replace_loop))
    if spec.get("gil_probe"):
        threads.append(threading.Thread(target=probe_loop))
    window_start = perf_counter()
    for thread in threads:
        thread.start()
    time.sleep(spec["seconds"])
    stop.set()
    for thread in threads:
        thread.join()
    window_end = perf_counter()
    gc.enable()
    sys.setswitchinterval(previous_interval)
    gc.callbacks.remove(recorder.gc_callback)
    for store in writers + readers:
        store.close()
    return _analyse_timing(
        spec,
        applied,
        wrapped,
        recorder,
        queries,
        mixed["count"],
        writer_ident.get("id"),
        probe,
        (window_start, window_end),
        module,
    )


def _analyse_timing(
    spec: dict[str, Any],
    applied: dict[str, str],
    wrapped: list[str],
    recorder: Recorder,
    queries: list[tuple[int, int, float, float, int]],
    mixed: int,
    writer_id: int | None,
    probe: list[tuple[float, float]],
    window: tuple[float, float],
    module: ModuleType,
) -> dict[str, Any]:
    other = [(start, end) for _, index, start, end, ok in queries if index != 0 and ok]
    replaced = [(end - start) * 1_000 for _, index, start, end, ok in queries if index == 0 and ok]
    errors = sum(1 for *_, ok in queries if not ok)
    writer_stages: dict[str, list[tuple[float, float]]] = {}
    reload_stages: dict[str, list[tuple[float, float]]] = {}
    durations: dict[str, list[float]] = {}
    for ident, stage, start, end in recorder.events:
        if ident == writer_id and stage == "reload.digest_block":
            stage = "write.digest_block"
        durations.setdefault(stage, []).append((end - start) * 1_000)
        target = writer_stages if ident == writer_id else reload_stages
        if stage.startswith("reload") or ident == writer_id:
            target.setdefault(stage, []).append((start, end))
    gc_spans: dict[str, list[tuple[float, float]]] = {}
    gc_summary: dict[str, dict[str, Any]] = {}
    for _, generation, start, end, collected in recorder.gc_events:
        key = f"gc.gen{generation}"
        gc_spans.setdefault(key, []).append((start, end))
        entry = gc_summary.setdefault(key, {"count": 0, "pause_ms": [], "collected": 0})
        entry["count"] += 1
        entry["pause_ms"].append((end - start) * 1_000)
        entry["collected"] += collected
    for entry in gc_summary.values():
        pauses = entry.pop("pause_ms")
        entry |= {
            "pause_total_ms": round(sum(pauses), 3),
            "pause_p95_ms": percentile(pauses, 0.95),
            "pause_max_ms": round(max(pauses), 3),
        }
    stage_ms = {
        stage: {
            "calls": len(values),
            "median_ms": round(statistics.median(values), 3),
            "max_ms": round(max(values), 3),
            "total_ms": round(sum(values), 3),
        }
        for stage, values in durations.items()
    }
    replacements = stage_ms.get("replace", {}).get("calls", 0)
    residuals = {}
    if replacements:
        total = stage_ms["replace"]["total_ms"]
        inner = stage_ms.get("prepare", {}).get("total_ms", 0) + stage_ms.get(
            "write.transaction", {}
        ).get("total_ms", 0)
        residuals["replace.teardown_and_lock_residual_ms_per_replacement"] = round(
            (total - inner) / replacements, 3
        )
        prepare_inner = stage_ms.get("prepare.normalise", {}).get("total_ms", 0)
        residuals["prepare.row_loop_and_checks_residual_ms_per_replacement"] = round(
            (stage_ms.get("prepare", {}).get("total_ms", 0) - prepare_inner) / replacements, 3
        )
        sql = sum(value["total_ms"] for key, value in stage_ms.items() if ".sql." in key)
        residuals["write.rows_digest_residual_ms_per_replacement"] = round(
            (stage_ms.get("write.rows", {}).get("total_ms", 0) - sql) / replacements, 3
        )
    intervals = {**{f"writer:{k}": v for k, v in writer_stages.items()}, **gc_spans}
    intervals |= {f"reader:{k}": v for k, v in reload_stages.items()}
    probe_by_stage = {}
    if probe:
        spans = {name: IntervalSet(values) for name, values in intervals.items()}
        for name, values in spans.items():
            late = [
                lateness * 1_000 for target, lateness in probe if values.overlaps(target, target)
            ]
            probe_by_stage[name] = summarise_latencies(late)
        probe_by_stage["(all)"] = summarise_latencies([late * 1_000 for _, late in probe])
    return {
        "case": spec["label"],
        "round": spec["round"],
        "order": spec["order"],
        "revision": spec["revision_info"],
        "ablations": applied,
        "instrumented_stages": wrapped,
        "fine_instrumentation": bool(spec.get("fine")),
        "environment": _environment(),
        "window_s": round(window[1] - window[0], 3),
        "P13_other_indexes_ms": summarise_latencies(
            [(end - start) * 1_000 for start, end in other]
        ),
        "replaced_index_ms_including_lock_wait": summarise_latencies(replaced),
        "errors": errors,
        "mixed_results": mixed,
        "other_index_latency_by_overlapping_stage": attribute_queries(other, intervals),
        "stage_durations": stage_ms,
        "stage_residuals": residuals,
        "gc": gc_summary,
        "gil_probe_lateness_ms": probe_by_stage,
        "module_has": {
            name: hasattr(module, name)
            for name in ("NORMALIZE_SLICE_VALUES", "_metadata_matches", "_digest_block")
        },
        "note": DIAGNOSTIC_NOTE,
    }


# --- child: P8 trade-off (the benchmark's 8 x 40 single-index workload, repeated) ----------


def _p8_round(store: Any, bench: ModuleType, executor: Any) -> dict[str, Any]:
    """One benchmark P8 round: 8 threads x 40 queries, per-call latency and throughput."""
    latencies: list[float] = []
    errors = [0]
    guard = threading.Lock()

    def worker(_: int) -> None:
        local = []
        for index in range(40):
            started = perf_counter()
            try:
                store.query(bench.QUESTIONS[index % len(bench.QUESTIONS)], top_k=12)
            except bench.DocumentIndexError:
                with guard:
                    errors[0] += 1
                continue
            local.append((perf_counter() - started) * 1_000)
        with guard:
            latencies.extend(local)

    started = perf_counter()
    with executor(8) as pool:
        list(pool.map(worker, range(8)))
    wall = perf_counter() - started
    return summarise_latencies(latencies) | {
        "throughput_qps": round(len(latencies) / wall, 1),
        "errors": errors[0],
    }


def child_p8(spec: dict[str, Any]) -> dict[str, Any]:
    """P8 for one case: 8 threads x 40 queries on one index, ``repetitions`` times.

    Any change that lowers P13 must keep P8 (contract section 10: no errors, per-call p95 <= 25 ms,
    throughput >= 2 x Chroma S0). Same ablations as the timing child; diagnostic only.
    """
    from concurrent.futures import ThreadPoolExecutor

    module, bench, graft = _child_imports(spec)
    context: dict[str, Any] = {"graft_commit": spec.get("graft_commit")}
    applied = apply_ablations(spec["ablations"], module, graft, context)
    backend, dim, count = spec["backend"], spec["dim"], spec["count"]
    chunks, embedder, _ = bench.workload(dim, count)
    store = bench.open_store(backend, Path(spec["workdir"]) / "p8" / "index.sqlite3", embedder)
    store.replace_chunks(chunks)
    for index in range(20):
        store.query(bench.QUESTIONS[index % len(bench.QUESTIONS)], top_k=12)
    repetitions = [
        _p8_round(store, bench, ThreadPoolExecutor) for _ in range(int(spec.get("repetitions", 5)))
    ]
    store.close()
    return {
        "case": spec["label"],
        "round": spec["round"],
        "order": spec["order"],
        "revision": spec["revision_info"],
        "ablations": applied,
        "backend": backend,
        "dim": dim,
        "P8_repetitions": repetitions,
        "P8_median_p95_ms": statistics.median(r["p95"] for r in repetitions),
        "P8_median_qps": statistics.median(r["throughput_qps"] for r in repetitions),
        "P8_errors": sum(r["errors"] for r in repetitions),
        "environment": _environment(),
        "note": DIAGNOSTIC_NOTE,
    }


# --- child: load-independent counts ----------


class _StageCounter:
    """Nested per-stage tracemalloc peak/net bytes, net blocks, GC collections, SQL statements."""

    def __init__(self, statements: dict[str, int]) -> None:
        self.stack: list[dict[str, Any]] = []
        self.totals: dict[str, dict[str, float]] = {}
        self.statements = statements

    def _gc(self) -> list[int]:
        return [entry["collections"] for entry in gc.get_stats()]

    def enter(self, stage: str) -> None:
        current, peak = tracemalloc.get_traced_memory()
        if self.stack:
            self.stack[-1]["peak"] = max(self.stack[-1]["peak"], peak)
        tracemalloc.reset_peak()
        self.stack.append(
            {
                "stage": stage,
                "start": current,
                "peak": current,
                "blocks": sys.getallocatedblocks(),
                "gc": self._gc(),
                "sql": self.statements["count"],
            }
        )

    def leave(self) -> None:
        current, peak = tracemalloc.get_traced_memory()
        frame = self.stack.pop()
        frame["peak"] = max(frame["peak"], peak)
        totals = self.totals.setdefault(frame["stage"], {"calls": 0})
        totals["calls"] += 1
        after_gc = self._gc()
        updates = {
            "peak_bytes": frame["peak"] - frame["start"],
            "net_bytes": current - frame["start"],
            "net_blocks": sys.getallocatedblocks() - frame["blocks"],
            "sql_statements": self.statements["count"] - frame["sql"],
        }
        for generation, (before, now) in enumerate(zip(frame["gc"], after_gc, strict=True)):
            updates[f"gc_gen{generation}_collections"] = now - before
        for key, value in updates.items():
            if key == "peak_bytes":
                totals["max_peak_bytes"] = max(totals.get("max_peak_bytes", 0), value)
            totals[key] = totals.get(key, 0) + value
        if self.stack:
            self.stack[-1]["peak"] = max(self.stack[-1]["peak"], frame["peak"])
        tracemalloc.reset_peak()

    def wrap(self, owner: Any, name: str, stage: str) -> bool:
        import inspect

        if not hasattr(owner, name):
            return False
        static = inspect.getattr_static(owner, name)
        original = getattr(owner, name)

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.enter(stage)
            try:
                return original(*args, **kwargs)
            finally:
                self.leave()

        setattr(owner, name, staticmethod(wrapper) if isinstance(static, staticmethod) else wrapper)
        return True


def child_counts(spec: dict[str, Any]) -> dict[str, Any]:
    """Single-threaded, deterministic: counts do not depend on machine load. Times are omitted."""
    module, bench, graft = _child_imports(spec)
    context: dict[str, Any] = {"graft_commit": spec.get("graft_commit")}
    applied = apply_ablations(spec["ablations"], module, graft, context)
    backend, dim, count = spec["backend"], spec["dim"], spec["count"]
    workdir = Path(spec["workdir"])
    _, embedder, _ = bench.workload(dim, count)
    generations = _build_generations(bench, count, embedder)
    _prepare_context(module, embedder, generations, context)
    statements = {"count": 0}
    counter = _StageCounter(statements)
    configure = module.SqliteDocumentStore._configure

    def configure_and_count(self: Any, connection: Any) -> None:
        configure(self, connection)

        def traced(_: str) -> None:
            statements["count"] += 1

        connection.set_trace_callback(traced)

    module.SqliteDocumentStore._configure = configure_and_count
    wrapped = []
    for owner_name, name, stage in WRITER_STAGES + RELOAD_STAGES + FINE_STAGES:
        owner = module if owner_name is None else getattr(module, owner_name)
        if counter.wrap(owner, name, stage):
            wrapped.append(stage)
    if hasattr(module.SqliteDocumentStore, "query"):
        counter.wrap(module.SqliteDocumentStore, "query", "query")
    path = workdir / f"counts-{backend}-{dim}-{os.getpid()}" / "index.sqlite3"
    cache = module.VectorCache(bench.DEFAULT_CEILING_MB)
    writer = bench.open_store(backend, path, embedder, cache)
    writer.replace_chunks(generations[0])
    gc.collect()
    if context.get("gc_freeze"):
        gc.freeze()
    tracemalloc.start()
    counter.totals.clear()
    replacements = int(spec.get("replacements", 3))
    for generation in range(1, replacements + 1):
        writer.replace_chunks(generations[generation])
    writer_totals = {key: dict(value) for key, value in counter.totals.items()}
    counter.totals.clear()
    reader = bench.open_store(backend, path, embedder, cache)
    counter.totals.clear()  # the open-time verify scan is not a reload
    reader.query(bench.QUESTIONS[0], top_k=12)  # the first query reloads the cache entry
    reload_totals = {key: dict(value) for key, value in counter.totals.items()}
    counter.totals.clear()
    warm = int(spec.get("warm_queries", 200))
    for index in range(warm):
        reader.query(bench.QUESTIONS[index % len(bench.QUESTIONS)], top_k=12)
    query_totals = {key: dict(value) for key, value in counter.totals.items()}
    tracemalloc.stop()
    reader.close()
    writer.close()

    def per_call(totals: dict[str, dict[str, float]], calls: int) -> dict[str, dict[str, float]]:
        return {
            stage: {
                key: (round(value / calls, 2) if key != "max_peak_bytes" else value)
                for key, value in values.items()
            }
            for stage, values in sorted(totals.items())
        }

    return {
        "case": spec["label"],
        "revision": spec["revision_info"],
        "ablations": applied,
        "environment": _environment(),
        "workload": {"backend": backend, "dim": dim, "count": count},
        "per_replacement": per_call(writer_totals, replacements),
        "first_query_with_reload": per_call(reload_totals, 1),
        "per_warm_query": per_call(query_totals, warm),
        "note": "Counts are per measured unit (replacement, reload query, warm query); 'calls' is "
        "calls of the stage per unit. peak_bytes sums, over those calls, the tracemalloc "
        "(Python + NumPy) peak above each call's starting traced size (for per-row stages this "
        "approximates transient volume); max_peak_bytes is the largest single-call peak; "
        "net_blocks is sys.getallocatedblocks() delta; gc_genN_collections are "
        "collections completed during the stage (gc.get_stats). No timings are reported.",
    }


# --- parent orchestration ----------


def _resolve(revision: str, base: str, candidate: str) -> str:
    return {"base": base, "candidate": candidate}.get(revision, revision)


def _run_child(mode: str, spec: dict[str, Any], output: Path) -> dict[str, Any]:
    spec_path = output.with_suffix(".spec.json")
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    completed = run_offline_python(
        [
            sys.executable,
            "-m",
            "scripts.document_index_p13_diagnostic",
            "child",
            mode,
            str(spec_path),
            str(output),
        ],
        capture_output=True,
    )
    if completed.returncode:
        return {"case": spec["label"], "error": completed.stderr[-2_000:]}
    result: dict[str, Any] = json.loads(output.read_text(encoding="utf-8"))
    return result


def _export_all(
    revisions: Iterable[str], scratch: Path
) -> tuple[dict[str, Path], dict[str, dict[str, str]]]:
    roots: dict[str, Path] = {}
    infos: dict[str, dict[str, str]] = {}
    for revision in sorted(set(revisions)):
        info = export_revision(revision, scratch / f"rev-{len(roots)}")
        roots[revision] = scratch / f"rev-{len(roots)}"
        infos[revision] = info
    return roots, infos


def command_run(args: argparse.Namespace) -> int:
    cases = [parse_case(text) for text in (args.case or DEFAULT_CASES)]
    out = invocation_path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    revisions = [_resolve(case["revision"], args.base, args.candidate) for case in cases]
    graft_revision = args.graft_revision or args.base
    with tempfile.TemporaryDirectory(
        prefix="p13-diagnostic-", ignore_cleanup_errors=True
    ) as scratch_name:
        scratch = Path(scratch_name)
        roots, infos = _export_all([*revisions, graft_revision], scratch)
        labels = [case["label"] for case in cases]
        by_label = {case["label"]: case for case in cases}
        results = []
        for round_index in range(args.rounds):
            order = rotated_order(labels, round_index)
            for position, label in enumerate(order):
                case = by_label[label]
                revision = _resolve(case["revision"], args.base, args.candidate)
                workdir = scratch / f"work-r{round_index + 1}-{label}"
                workdir.mkdir()
                spec = {
                    "label": label,
                    "round": round_index + 1,
                    "order": position + 1,
                    "source_root": str(roots[revision]),
                    "revision_info": infos[revision],
                    "graft_root": str(roots[graft_revision]),
                    "graft_commit": infos[graft_revision]["commit"],
                    "ablations": case["ablations"],
                    "backend": args.backend,
                    "dim": args.dim,
                    "count": args.count,
                    "seconds": args.seconds,
                    "workdir": str(workdir),
                    "fine": args.fine,
                    "gil_probe": args.gil_probe,
                }
                output = out / f"r{round_index + 1}-{position + 1}-{label}.json"
                mode = "p8" if args.command == "p8" else "timing"
                spec["repetitions"] = getattr(args, "repetitions", 5)
                result = _run_child(mode, spec, output)
                results.append(result)
                if mode == "p8":
                    print(
                        f"round {round_index + 1} #{position + 1} {label}: P8 median p95 "
                        f"{result.get('P8_median_p95_ms')} ms, "
                        f"{result.get('P8_median_qps')} q/s, errors {result.get('P8_errors')}"
                        + (f" ERROR {result['error'][-300:]}" if "error" in result else ""),
                        flush=True,
                    )
                    shutil.rmtree(workdir, ignore_errors=True)
                    continue
                other = result.get("P13_other_indexes_ms", {})
                print(
                    f"round {round_index + 1} #{position + 1} {label}: "
                    f"other p95 {other.get('p95')} ms (n={other.get('n')}), "
                    f"errors {result.get('errors')}, mixed {result.get('mixed_results')}"
                    + (f" ERROR {result['error'][-300:]}" if "error" in result else ""),
                    flush=True,
                )
                shutil.rmtree(workdir, ignore_errors=True)
    summary = render_p8(results) if args.command == "p8" else render_summary(results)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    print(f"Wrote {out / 'summary.md'}")
    return 0


def command_counts(args: argparse.Namespace) -> int:
    cases = [parse_case(text) for text in (args.case or DEFAULT_CASES)]
    out = invocation_path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    revisions = [_resolve(case["revision"], args.base, args.candidate) for case in cases]
    graft_revision = args.graft_revision or args.base
    results = []
    with tempfile.TemporaryDirectory(
        prefix="p13-counts-", ignore_cleanup_errors=True
    ) as scratch_name:
        scratch = Path(scratch_name)
        roots, infos = _export_all([*revisions, graft_revision], scratch)
        for case in cases:
            revision = _resolve(case["revision"], args.base, args.candidate)
            workdir = scratch / f"work-{case['label']}"
            workdir.mkdir()
            spec = {
                "label": case["label"],
                "source_root": str(roots[revision]),
                "revision_info": infos[revision],
                "graft_root": str(roots[graft_revision]),
                "graft_commit": infos[graft_revision]["commit"],
                "ablations": case["ablations"],
                "backend": args.backend,
                "dim": args.dim,
                "count": args.count,
                "workdir": str(workdir),
                "replacements": args.replacements,
                "warm_queries": args.warm_queries,
            }
            result = _run_child("counts", spec, out / f"counts-{case['label']}.json")
            results.append(result)
            print(f"counts {case['label']}: {'ERROR' if 'error' in result else 'ok'}", flush=True)
            if "error" in result:
                print(result["error"][-1_500:])
    (out / "counts.md").write_text(render_counts(results), encoding="utf-8")
    print(f"Wrote {out / 'counts.md'}")
    return 0


def render_summary(results: Sequence[dict[str, Any]]) -> str:
    lines = [
        "# P13 diagnostic timing (diagnostic only)",
        "",
        DIAGNOSTIC_NOTE,
        "",
        "| Round | Order | Case | Commit | Other p95 (ms) | n | >25 ms | Replaced p95 (ms) "
        "| Errors | Mixed | GC pauses (total ms) |",
        "|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for result in results:
        if "error" in result:
            lines.append(f"| ? | ? | {result['case']} | error | | | | | | | |")
            continue
        other = result["P13_other_indexes_ms"]
        gc_total = sum(entry["pause_total_ms"] for entry in result["gc"].values())
        lines.append(
            f"| {result['round']} | {result['order']} | {result['case']} | "
            f"{result['revision']['commit'][:7]} | {other['p95']} | {other['n']} | "
            f"{other['over_limit']} | {result['replaced_index_ms_including_lock_wait']['p95']} | "
            f"{result['errors']} | {result['mixed_results']} | {round(gc_total, 1)} |"
        )
    by_case: dict[str, list[float]] = {}
    by_round: dict[int, dict[str, float]] = {}
    for result in results:
        if "error" in result or result["P13_other_indexes_ms"]["p95"] is None:
            continue
        p95 = result["P13_other_indexes_ms"]["p95"]
        by_case.setdefault(result["case"], []).append(p95)
        by_round.setdefault(result["round"], {})[result["case"]] = p95
    lines += ["", "| Case | Rounds | Median p95 (ms) | Min | Max | Paired median vs base (ms) |"]
    lines.append("|---|---:|---:|---:|---:|---:|")
    for case, values in by_case.items():
        paired = [
            cases[case] - cases["base"]
            for cases in by_round.values()
            if "base" in cases and case in cases
        ]
        lines.append(
            f"| {case} | {len(values)} | {round(statistics.median(values), 3)} | "
            f"{min(values)} | {max(values)} | "
            f"{round(statistics.median(paired), 3) if paired else 'n/a'} |"
        )
    return "\n".join(lines) + "\n"


def render_p8(results: Sequence[dict[str, Any]]) -> str:
    lines = [
        "# P8 trade-off (diagnostic only)",
        "",
        DIAGNOSTIC_NOTE,
        "",
        "| Round | Order | Case | Commit | Dim | Median p95 (ms) | Median q/s | Errors |",
        "|---:|---:|---|---|---:|---:|---:|---:|",
    ]
    by_case: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        if "error" in result:
            lines.append(f"| ? | ? | {result['case']} | error | | | | |")
            continue
        by_case.setdefault(result["case"], []).append(result)
        lines.append(
            f"| {result['round']} | {result['order']} | {result['case']} | "
            f"{result['revision']['commit'][:7]} | {result['dim']} | "
            f"{result['P8_median_p95_ms']} | {result['P8_median_qps']} | {result['P8_errors']} |"
        )
    lines += [
        "",
        "| Case | Rounds | Median p95 (ms) | Max p95 (ms) | Median q/s | Min q/s |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for case, rows in by_case.items():
        p95s = [row["P8_median_p95_ms"] for row in rows]
        qps = [row["P8_median_qps"] for row in rows]
        lines.append(
            f"| {case} | {len(rows)} | {statistics.median(p95s)} | {max(p95s)} | "
            f"{statistics.median(qps)} | {min(qps)} |"
        )
    return "\n".join(lines) + "\n"


def render_counts(results: Sequence[dict[str, Any]]) -> str:
    lines = ["# P13 load-independent counts (no timings)", ""]
    for result in results:
        if "error" in result:
            lines += [f"## {result['case']}: error", "", "```", result["error"][-1_500:], "```"]
            continue
        lines += [
            f"## {result['case']} ({result['revision']['commit'][:7]}; "
            f"ablations {result['ablations'] or 'none'})",
            "",
        ]
        for unit in ("per_replacement", "first_query_with_reload", "per_warm_query"):
            lines += [
                f"### {unit}",
                "",
                "| Stage | Calls | Sum of peaks KiB | Max peak KiB | Net KiB | Net blocks | SQL "
                "| GC gen0 | GC gen1 | GC gen2 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
            for stage, values in result[unit].items():
                lines.append(
                    f"| {stage} | {values.get('calls')} | "
                    f"{round(values.get('peak_bytes', 0) / 1024, 1)} | "
                    f"{round(values.get('max_peak_bytes', 0) / 1024, 1)} | "
                    f"{round(values.get('net_bytes', 0) / 1024, 1)} | "
                    f"{values.get('net_blocks')} | {values.get('sql_statements')} | "
                    f"{values.get('gc_gen0_collections')} | {values.get('gc_gen1_collections')} | "
                    f"{values.get('gc_gen2_collections')} |"
                )
            lines.append("")
    return "\n".join(lines) + "\n"


def command_summarise(args: argparse.Namespace) -> int:
    directory = invocation_path(args.directory)
    results = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("r*-*.json"))
        if not path.name.endswith(".spec.json")
    ]
    print(render_summary(results))
    return 0


def command_child(args: argparse.Namespace) -> int:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    children = {"timing": child_timing, "counts": child_counts, "p8": child_p8}
    result = children[args.mode](spec)
    Path(args.output).write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "p8", "counts"):
        sub = commands.add_parser(name)
        sub.add_argument("--base", default=DEFAULT_BASE)
        sub.add_argument("--candidate", default=DEFAULT_CANDIDATE)
        sub.add_argument("--graft-revision", default=None)
        sub.add_argument("--case", action="append", help="label=revision[:ablation+...]")
        sub.add_argument("--backend", default="sqlite", choices=("sqlite", "sqlite-keyed"))
        sub.add_argument("--dim", type=int, default=384)
        sub.add_argument("--count", type=int, default=5_000)
        sub.add_argument("--out", required=True)
        if name in ("run", "p8"):
            sub.add_argument("--rounds", type=int, default=4)
            sub.add_argument("--seconds", type=float, default=8.0)
            sub.add_argument("--repetitions", type=int, default=5, help="p8: 8x40 runs per case")
            sub.add_argument("--fine", action="store_true", help="also wrap per-row functions")
            sub.add_argument("--gil-probe", action="store_true", help="1 ms lateness probe")
        else:
            sub.add_argument("--replacements", type=int, default=3)
            sub.add_argument("--warm-queries", type=int, default=200)
    summarise = commands.add_parser("summarise")
    summarise.add_argument("directory")
    child = commands.add_parser("child")
    child.add_argument("mode", choices=("timing", "counts", "p8"))
    child.add_argument("spec")
    child.add_argument("output")
    args = parser.parse_args(argv)
    if args.command in ("run", "p8"):
        if args.rounds < 4:
            print("note: fewer than 4 rounds is exploratory only", file=sys.stderr)
        return command_run(args)
    if args.command == "counts":
        return command_counts(args)
    if args.command == "summarise":
        return command_summarise(args)
    return command_child(args)


if __name__ == "__main__":
    sys.exit(main())
