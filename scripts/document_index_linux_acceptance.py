"""Summarize a controlled Linux run for amendment A1 / A1-M (contract section 15, decision 11).

``python -m scripts.document_index_linux_acceptance P13_JSON P9_JSON [--output FILE]``

Reads the ``p13-matrix`` and ``p9-matrix`` outputs of ``scripts/document_index_benchmark.py`` and
prints a Markdown report: every round, each round's contention evidence (CPU steal and busy share
from ``/proc/stat``, load average), configuration medians and the acceptance outcomes. Nothing is
dropped: a round with errors, mixed results or thread exceptions is a failure; a round with more
than 5 % steal is flagged as contended, kept, and reported, never silently replaced. This is a
report, not a CI gate; the owner decides acceptance.
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any

P13_LIMIT_MS = 25.0
STEAL_FLAG = 0.05
PRODUCTION = {
    "array": "MCP, Streamlit (production)",
    "array-cached": "API, benchmark cache wrapper (production)",
    "array-bound": "API, workspace-bound as composed (production)",
    "list": "original list workload (regression evidence)",
    "production-list": "compatibility diagnostic",
}


def contention(run: dict[str, Any]) -> dict[str, float | None]:
    before, after = run.get("host_before") or {}, run.get("host_after") or {}
    ticks_a, ticks_b = before.get("cpu_ticks"), after.get("cpu_ticks")
    load = (before.get("loadavg") or [None])[0]
    if not ticks_a or not ticks_b:
        return {"steal": None, "busy": None, "load_before": load}
    delta = [b - a for a, b in zip(ticks_a, ticks_b, strict=False)]
    total = sum(delta[:8]) or 1
    idle = delta[3] + delta[4]
    return {"steal": delta[7] / total, "busy": 1 - idle / total, "load_before": load}


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.1f}%"


def p13_report(data: dict[str, Any]) -> list[str]:
    lines = [
        "## P13 (other-index query p95, limit 25 ms)",
        "",
        "|Case|Interface role|Round p95 ms|Median|Rounds over 25|Errors|Mixed|Exceptions|"
        "Max steal|Contended rounds|Strict (every round)|Median outcome|",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for case, runs in data["raw"].items():
        rounds = runs["p13"]
        p95s = [(r["P13_other_indexes_ms"] or {}).get("p95", float("inf")) for r in rounds]
        errors = sum(r["errors"] for r in rounds)
        mixed = sum(r["mixed_results"] for r in rounds)
        exceptions = sum(len(r.get("exceptions") or []) for r in rounds)
        steals = [contention(r)["steal"] for r in rounds]
        known = [s for s in steals if s is not None]
        flagged = sum(s is not None and s > STEAL_FLAG for s in steals)
        clean = errors == 0 and mixed == 0 and exceptions == 0
        median = statistics.median(p95s)
        strict = clean and all(p <= P13_LIMIT_MS for p in p95s)
        lines.append(
            f"|{case}|{PRODUCTION.get(case.rsplit('/', 1)[1], '?')}|"
            f"{', '.join(f'{p:.2f}' for p in p95s)}|{median:.2f}|"
            f"{sum(p > P13_LIMIT_MS for p in p95s)}/{len(p95s)}|{errors}|{mixed}|{exceptions}|"
            f"{_pct(max(known) if known else None)}|{flagged}|{'pass' if strict else 'FAIL'}|"
            f"{'pass' if clean and median <= P13_LIMIT_MS else 'FAIL'}|"
        )
    return lines


def p9_report(data: dict[str, Any]) -> list[str]:
    lines = [
        "## P9 (peak working-set increase, every run against the limit)",
        "",
        "|Case|Peaks MiB|Median|Limit|Exceedances|Peak source|Reset at baseline|Outcome|",
        "|---|---|---|---|---|---|---|---|",
    ]
    for case, row in data["summary"].items():
        ok = row["exceedances"] == 0
        lines.append(
            f"|{case}|{', '.join(f'{p:.2f}' for p in row['peaks_mb'])}|{row['median_mb']:.2f}|"
            f"{row['limit_mb']}|{row['exceedances']}|{row['peak_source']}|"
            f"{row['peak_reset_at_baseline']}|{'pass' if ok else 'FAIL'}|"
        )
    lines += ["", "|Native control (64 MiB)|Peak delta MiB|Detected|", "|---|---|---|"]
    for kind, control in data["controls"].items():
        lines.append(f"|{kind}|{control['peak_delta_mb']}|{control['detected']}|")
    return lines


def render(p13: dict[str, Any], p9: dict[str, Any]) -> str:
    env = p13["environment"]
    header = [
        "# Controlled Linux run (amendment A1 / A1-M)",
        "",
        f"Environment: {env['platform']}, {env['logical_cpus']} logical CPUs, Python "
        f"{env['python']}, NumPy {env['numpy']}, SQLite {env['sqlite']}, SQLCipher "
        f"{env['sqlcipher']}, seed {env['seed']}. Rounds: P13 {p13['rounds']}, P9 {p9['rounds']}.",
        "Shared-runner hardware is not production hardware; no production-hardware claim is made.",
        "",
    ]
    return "\n".join(header + p13_report(p13) + [""] + p9_report(p9)) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("p13", type=Path)
    parser.add_argument("p9", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    text = render(
        json.loads(args.p13.read_text(encoding="utf-8-sig")),
        json.loads(args.p9.read_text(encoding="utf-8-sig")),
    )
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
