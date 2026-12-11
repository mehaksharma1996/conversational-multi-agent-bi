"""API chart serialization avoids orjson and keeps its payload (orjson advisories, interim).

orjson 3.12.0 has unpatched serializer heap overflows (PYSEC-2026-4404, PYSEC-2026-4406).
Plotly's default ``auto`` JSON engine selects orjson whenever it is installed, and chart labels
and values come from uploaded datasets. The API therefore serializes charts with Plotly's
standard-library ``json`` engine. These tests pin both halves: orjson is never called on that
path, and the parsed payload equals what the orjson engine produced. Kaleido (PDF chart images)
still calls orjson; this does not remediate the package advisories.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import orjson
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import pytest
from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.api.serializers import _figure_payload
from config.settings import Settings
from src.analytics.anomaly_detection import recommend_anomaly_features
from src.analytics.pipeline import build_analysis_bundle
from src.profiling.data_profiler import profile_dataframe
from src.profiling.schema_mapper import map_schema
from tests.test_utils import isolated_directory_path

LABELS = ["Café Ünïcode", "日本語店", "emoji 🚀", "<script>x</script>", 'quote "q" \\ back']


@pytest.fixture
def orjson_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record every orjson.dumps call (Plotly looks the function up at call time)."""
    calls: list[str] = []
    real: Callable[..., bytes] = orjson.dumps

    def spy(*args: Any, **kwargs: Any) -> bytes:
        calls.append("dumps")
        return real(*args, **kwargs)

    monkeypatch.setattr(orjson, "dumps", spy)
    yield calls


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        app_data_dir=tmp_path,
        sqlite_db_path=tmp_path / "sqlite" / "app.db",
        chroma_persist_dir=tmp_path / "vectorstore",
        gemini_api_key=None,
        gemini_model="gemini-2.5-flash",
        embedding_model="all-MiniLM-L6-v2",
        max_tabular_upload_bytes=20_000,
        max_tabular_rows=200,
    )


def _csv() -> bytes:
    rows = ["transaction_date,amount,merchant,customer_id"]
    for index in range(40):
        amount = "" if index == 3 else f"{10 + (index * 7) % 23}.{index:02d}"
        if index == 39:
            amount = "1000000000000.5"
        merchant = LABELS[index % len(LABELS)].replace('"', '""')
        rows.append(f'2026-01-{index % 28 + 1:02d},{amount},"{merchant}",customer-{index % 3}')
    return ("\n".join(rows) + "\n").encode()


def _uploaded_dataset_frame() -> pd.DataFrame:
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
    return frame


def _pipeline_figures() -> list[tuple[str, go.Figure]]:
    frame = _uploaded_dataset_frame()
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
    return [(f"{chart.chart_type}:{chart.title}", chart.figure) for chart in bundle.chart_specs]


def _edge_figures() -> list[tuple[str, go.Figure]]:
    edge = pd.DataFrame(
        {
            "when": pd.to_datetime(["2026-01-01", "2026-01-02", None]).tz_localize("UTC"),
            "value": [np.int64(2**53 + 1), np.nan, -0.0],
            "label": ["α", None, "z"],
        }
    )
    return [
        ("bar with null label", px.bar(edge, x="label", y="value")),
        ("scatter over aware datetimes", px.scatter(edge, x="when", y="value")),
        (
            "non-finite floats",
            go.Figure(go.Scatter(x=[1, 2, 3], y=[math.inf, -math.inf, math.nan])),
        ),
        (
            "numpy float32",
            go.Figure(go.Bar(x=np.array(["a", "b"]), y=np.array([0.1, 1 / 3], dtype=np.float32))),
        ),
        (
            "date objects and None",
            go.Figure(
                go.Scatter(
                    x=[dt.date(2026, 1, 1), dt.datetime(2026, 1, 2, 3, 4, 5, 678901)],
                    y=[None, 1],
                )
            ),
        ),
    ]


def _strict(payload: dict[str, Any]) -> None:
    """The payload must be standard JSON: no NaN or Infinity tokens reach the client."""

    def reject(token: str) -> None:
        raise AssertionError(f"non-standard JSON constant {token}")

    json.loads(json.dumps(payload, allow_nan=False), parse_constant=reject)


def test_the_spy_sees_plotly_auto_engine_calls(orjson_calls: list[str]) -> None:
    # Control: without the explicit engine, Plotly would serialize through orjson.
    figure = _edge_figures()[0][1]
    figure.to_json()
    assert orjson_calls


def test_chart_payloads_are_built_without_calling_orjson(orjson_calls: list[str]) -> None:
    for _, figure in _pipeline_figures() + _edge_figures():
        _figure_payload(figure)
    assert orjson_calls == []


@pytest.mark.parametrize(
    ("name", "figure"), _pipeline_figures() + _edge_figures(), ids=lambda value: str(value)[:40]
)
def test_chart_payload_matches_the_orjson_engine(name: str, figure: go.Figure) -> None:
    payload = _figure_payload(figure)

    assert payload == json.loads(figure.to_json(engine="orjson")), name
    _strict(payload)


def test_the_pipeline_covers_every_chart_kind_the_api_returns() -> None:
    kinds = {name.split(":")[0] for name, _ in _pipeline_figures()}
    assert {"line", "histogram", "bar", "scatter"} <= kinds


def test_api_analysis_charts_never_call_orjson(orjson_calls: list[str]) -> None:
    client = TestClient(create_app(settings=_settings(isolated_directory_path("chart_json"))))
    workspace = client.post("/api/v1/workspaces")
    assert workspace.status_code == 201
    upload = client.post(
        f"/api/v1/workspaces/{workspace.json()['id']}/tabular-uploads",
        files={"file": ("labels.csv", _csv(), "text/csv")},
    )
    assert upload.status_code == 201
    dataset = client.post(f"/api/v1/tabular-uploads/{upload.json()['id']}/dataset", json={})
    assert dataset.status_code == 201
    mapping = {
        "amount": "amount",
        "date": "transaction_date",
        "customer_id": "customer_id",
        "merchant": "merchant",
        "location": None,
        "label": None,
    }
    dataset_id = dataset.json()["id"]
    confirmed = client.put(f"/api/v1/datasets/{dataset_id}/schema-mapping", json=mapping)
    assert confirmed.status_code == 200

    analysis = client.post(f"/api/v1/datasets/{dataset_id}/analyses", json={})

    assert analysis.status_code == 201
    charts = analysis.json()["charts"]
    assert charts and all(chart["figure"]["data"] for chart in charts)
    serialized = json.dumps(charts, ensure_ascii=False)
    assert "日本語店" in serialized and "emoji 🚀" in serialized
    assert orjson_calls == []
