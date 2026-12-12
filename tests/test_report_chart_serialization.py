"""PDF report chart images never reach orjson (orjson advisories, #243).

Before kaleido 1.5.2, ``src.reporting.pdf_report`` -> ``plotly.io.to_image`` -> kaleido serialized
every chart spec with ``orjson.dumps``. Chart titles, labels, and values come from uploaded
datasets, and orjson has unpatched serializer heap overflows (PYSEC-2026-4404, PYSEC-2026-4406).
Kaleido 1.5.2 hands the spec to choreographer, which serializes it with Plotly's standard-library
``PlotlyJSONEncoder``. These tests pin that path:

* the installed kaleido is 1.5.2 or later, and neither it nor choreographer requires orjson. This
  is the regression guard that runs everywhere; it fails on kaleido 1.4.0;
* the serializer kaleido 1.5.2 delegates to (choreographer with ``PlotlyJSONEncoder``) turns the
  spec built for each report chart into strict JSON without calling orjson. It keeps every
  Unicode label, and the payload equals the previous orjson serialization, typed numeric arrays
  included (browser-free; it exercises that serializer directly, not kaleido's call into it);
* a full PDF export with embedded chart images calls neither ``orjson.dumps`` nor
  ``orjson.loads`` and carries the uploaded labels to the browser. It fails on kaleido 1.4.0. It
  needs Chrome and skips when chart export is unavailable.

The API chart path is pinned separately in ``tests/test_chart_json_engine.py``. orjson itself
stays installed because chromadb requires it, so this does not remediate #243.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from importlib.metadata import requires, version
from typing import Any

import numpy as np
import orjson
import pandas as pd
import pytest
from packaging.requirements import Requirement
from packaging.version import Version
from plotly.io._utils import validate_coerce_fig_to_dict

from src.agents.report_agent import BusinessReport, ReportSection
from src.analytics.anomaly_detection import recommend_anomaly_features
from src.analytics.pipeline import build_analysis_bundle
from src.charts.chart_builder import ChartSpec
from src.profiling.data_profiler import profile_dataframe
from src.profiling.schema_mapper import map_schema
from src.reporting.pdf_report import build_report_pdf, chart_export_error

LABELS = ["Café Ünïcode", "日本語店", "emoji 🚀", "<script>x</script>", 'quote "q" \\ back']
# The options src.reporting.pdf_report passes to plotly.io.to_image.
PDF_IMAGE_OPTIONS = {"format": "png", "width": 900, "height": 500, "scale": 1}


@pytest.fixture
def orjson_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record every orjson.dumps and orjson.loads call made through the module attributes."""
    calls: list[str] = []

    def spy(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(orjson, "dumps", spy("dumps", orjson.dumps))
    monkeypatch.setattr(orjson, "loads", spy("loads", orjson.loads))
    yield calls


def _uploaded_dataset_charts() -> list[ChartSpec]:
    frame = pd.DataFrame(
        {
            "transaction_date": pd.date_range("2026-01-01", periods=60).astype(str),
            "amount": [float(10 + (i * 7) % 23) + (0.123456789 if i % 5 else 0) for i in range(60)],
            "quantity": [i % 4 + 1 for i in range(60)],
            "merchant": [LABELS[i % len(LABELS)] for i in range(60)],
        }
    )
    frame.loc[3, "amount"] = np.nan
    frame.loc[59, "amount"] = 1e12
    profile = profile_dataframe(frame)
    mapping = map_schema(profile)
    bundle = build_analysis_bundle(
        dataframe=frame,
        profile=profile,
        schema_mapping=mapping,
        anomaly_features=recommend_anomaly_features(profile, mapping),
        anomaly_contamination=0.05,
        document_status=None,
    )
    return list(bundle.chart_specs)


def _requires_orjson(distribution: str) -> bool:
    for raw in requires(distribution) or []:
        requirement = Requirement(raw)
        if requirement.name.casefold() != "orjson":
            continue
        if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
            return True
    return False


def _strict(payload: Any) -> None:
    def reject(token: str) -> None:
        raise AssertionError(f"non-standard JSON constant {token}")

    json.loads(json.dumps(payload, allow_nan=False), parse_constant=reject)


def _leaves(payload: Any) -> list[Any]:
    """Every scalar in a decoded JSON payload: labels and values, unescaped."""
    if isinstance(payload, dict):
        return [leaf for value in payload.values() for leaf in _leaves(value)]
    if isinstance(payload, list):
        return [leaf for value in payload for leaf in _leaves(value)]
    return [payload]


def _assert_carries_uploaded_content(payload: Any) -> None:
    # Numeric arrays travel as Plotly typed arrays ({"dtype", "bdata"}), so values such as the
    # 1e12 amount and the missing (NaN) amount are compared bit for bit in
    # test_kaleido_spec_payload_matches_the_previous_orjson_serialization instead.
    leaves = _leaves(payload)
    for label in LABELS:
        assert label in leaves, label


def test_the_spy_sees_orjson_calls(orjson_calls: list[str]) -> None:
    # Control: Plotly's default "auto" engine still selects orjson while it is installed.
    _uploaded_dataset_charts()[0].figure.to_json()
    assert "dumps" in orjson_calls


def test_pdf_chart_libraries_do_not_require_orjson() -> None:
    assert Version(version("kaleido")) >= Version("1.5.2")
    assert not _requires_orjson("kaleido")
    assert not _requires_orjson("choreographer")


def test_report_charts_cover_uploaded_labels_and_edge_values() -> None:
    charts = _uploaded_dataset_charts()
    payloads = [json.loads(chart.figure.to_json(engine="json")) for chart in charts]

    assert {"line", "histogram", "bar", "scatter"} <= {chart.chart_type for chart in charts}
    _assert_carries_uploaded_content(payloads)


def test_kaleido_chart_specs_serialize_without_orjson(orjson_calls: list[str]) -> None:
    import kaleido  # noqa: F401  # importing kaleido registers PlotlyJSONEncoder with choreographer
    from choreographer.channels import _wire
    from kaleido._utils import fig_tools

    decoded_specs = []
    for chart in _uploaded_dataset_charts():
        figure = validate_coerce_fig_to_dict(chart.figure, True)
        spec = fig_tools.coerce_for_js(figure, None, PDF_IMAGE_OPTIONS)
        decoded = json.loads(_wire.serialize_str(spec))
        _strict(decoded)
        assert decoded["format"] == "png" and decoded["width"] == 900
        decoded_specs.append(decoded)

    assert orjson_calls == []
    _assert_carries_uploaded_content(decoded_specs)


def test_kaleido_spec_payload_matches_the_previous_orjson_serialization() -> None:
    import kaleido  # noqa: F401
    from choreographer.channels import _wire
    from kaleido._utils import fig_tools

    for chart in _uploaded_dataset_charts():
        figure = validate_coerce_fig_to_dict(chart.figure, True)
        spec = fig_tools.coerce_for_js(figure, None, PDF_IMAGE_OPTIONS)
        stdlib_payload = json.loads(_wire.serialize_str(spec))["data"]

        assert stdlib_payload == json.loads(chart.figure.to_json(engine="orjson")), chart.title


def test_pdf_report_chart_images_never_call_orjson(
    orjson_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    charts = [chart for chart in _uploaded_dataset_charts() if chart.chart_type == "bar"][:1]
    assert charts and "日本語店" in _leaves(json.loads(charts[0].figure.to_json(engine="json")))
    problem = chart_export_error(charts)
    if problem is not None:
        pytest.skip(f"chart export unavailable here: {problem}")

    from choreographer.channels import _wire

    sent: list[str] = []
    real_serialize_str = _wire.serialize_str

    def record(obj: Any) -> str:
        message = real_serialize_str(obj)
        sent.append(message)
        return message

    monkeypatch.setattr(_wire, "serialize_str", record)
    report = BusinessReport(
        title="Отчёт 日本語店",
        sections=[ReportSection(title="Summary", body="Uploaded labels.", bullets=["emoji 🚀"])],
    )

    pdf_bytes = build_report_pdf(report, chart_specs=charts)

    assert pdf_bytes.startswith(b"%PDF")
    assert pdf_bytes.count(b"/Subtype /Image") >= len(charts)
    assert any("日本語店" in _leaves(json.loads(message)) for message in sent)
    assert orjson_calls == []
