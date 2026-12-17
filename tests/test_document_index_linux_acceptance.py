"""Amendment A1 / A1-M benchmark support: the ``array-bound`` interface and the Linux report."""

from __future__ import annotations

from typing import Any

from scripts import document_index_benchmark as bench
from scripts.document_index_linux_acceptance import contention, p9_report, p13_report


def test_array_bound_interface_binds_the_workspace_like_the_api() -> None:
    _, base, _ = bench.workload(8, 16)
    cached = bench.interface_embedder(base, "array-cached")
    bound = bench.interface_embedder(base, "array-bound")
    assert cached._bound is None
    assert bound._bound is not None
    texts = list(base.table)[:4]
    assert (bound.embed_array(texts) == cached.embed_array(texts)).all()


def test_host_sample_records_load_or_ticks() -> None:
    sample = bench.host_sample()
    assert "time" in sample


def _p13_run(p95: float, *, errors: int = 0, steal_ticks: int = 0) -> dict[str, Any]:
    before = [100, 0, 50, 800, 0, 0, 0, 0, 0, 0]
    after = [400, 0, 100, 1400, 0, 0, 0, steal_ticks, 0, 0]
    return {
        "P13_other_indexes_ms": {"p95": p95},
        "errors": errors,
        "mixed_results": 0,
        "host_before": {"cpu_ticks": before, "loadavg": [0.5]},
        "host_after": {"cpu_ticks": after},
    }


def test_contention_reports_steal_and_busy_share() -> None:
    shares = contention(_p13_run(1.0, steal_ticks=100))
    assert shares["steal"] == 100 / 1050
    busy = shares["busy"]
    assert busy is not None and round(busy, 3) == round(1 - 600 / 1050, 3)
    assert contention({"P13_other_indexes_ms": None})["steal"] is None


def test_p13_report_keeps_every_round_and_separates_strict_from_median() -> None:
    data = {
        "raw": {
            "sqlite/384/array-bound": {"p13": [_p13_run(p) for p in (10, 12, 30, 11)]},
            "sqlite/384/array": {"p13": [_p13_run(5, errors=1)] + [_p13_run(5)] * 3},
            "sqlite/384/list": {"p13": [_p13_run(9, steal_ticks=200)] * 4},
        }
    }
    rows = {line.split("|")[1]: line.split("|") for line in p13_report(data)[4:]}
    bound = rows["sqlite/384/array-bound"]
    assert bound[3] == "10.00, 12.00, 30.00, 11.00" and bound[5] == "1/4"
    assert bound[11:13] == ["FAIL", "pass"]
    assert rows["sqlite/384/array"][11:13] == ["FAIL", "FAIL"]  # an error fails both outcomes
    assert rows["sqlite/384/list"][10] == "4"  # contended rounds flagged, never dropped


def test_p9_report_fails_on_any_individual_exceedance() -> None:
    data = {
        "summary": {
            "sqlite/1024/array-cached": {
                "peaks_mb": [103.7, 121.2, 103.6],
                "median_mb": 103.7,
                "limit_mb": 104.7,
                "exceedances": 1,
                "peak_source": "VmHWM",
                "peak_reset_at_baseline": True,
            }
        },
        "controls": {"numpy": {"peak_delta_mb": 64.0, "detected": True}},
    }
    row = p9_report(data)[4].split("|")
    assert row[5] == "1" and row[8] == "FAIL"
