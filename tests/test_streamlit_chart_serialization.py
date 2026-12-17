"""Streamlit charts request Plotly's standard-library JSON engine (orjson advisories, #243).

``st.plotly_chart`` serializes each figure with Plotly's process default JSON engine, and Plotly's
default ``auto`` engine picks orjson whenever it can import it. orjson 3.12.0 had unpatched
serializer advisories (PYSEC-2026-4403 to PYSEC-2026-4406), and chart labels and values come
from uploaded datasets. orjson is no longer installed (chromadb, its only requirer, was removed in
SEC-2 S5). Both Streamlit chart call sites (the dashboard and the chat panel) still render through
``src.ui.plotly_charts.render_plotly_chart``, which selects the standard-library engine, so a
future transitive orjson cannot be selected silently.

These tests drive the real Streamlit element through ``AppTest``. They check that:

* dashboard and chat charts built from labels with Unicode, nulls, markup and quotes, and from
  values with NaN, infinities, -0.0, 2**53 + 1, float32 and dates, request only the ``json``
  engine;
* the controls fail: plain ``st.plotly_chart``, and the helper forced back to ``auto``, both
  request ``auto``, so the spy and the path are live;
* the spec Streamlit sends to the browser equals Plotly's own ``json``-engine serialization.
  Equality with the former orjson serialization was demonstrated while orjson was installed and
  cannot be rerun without it;
* the default engine is restored afterwards, even when rendering raises, and concurrent sessions
  take turns;
* no other ``st.plotly_chart`` call site exists in the Streamlit UI.

Not covered: Streamlit internals other than ``plotly_chart`` (``st.json`` and ``st.dataframe`` do
not use orjson in Streamlit 1.68), and any later Streamlit release that serializes figures
differently.
"""

from __future__ import annotations

import ast
import json
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

# Streamlit is an optional, developer-only environment (requirements-streamlit.lock); these UI
# tests run there and in the CI streamlit-dev job, and skip in the production environment.
pytest.importorskip("streamlit")

import plotly.graph_objects as go  # noqa: E402
import plotly.io as pio  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

from config.settings import Settings  # noqa: E402
from src.analytics.anomaly_detection import recommend_anomaly_features  # noqa: E402
from src.analytics.pipeline import build_analysis_bundle  # noqa: E402
from src.charts.chart_builder import ChartSpec  # noqa: E402
from src.memory.session_keys import CHAT_MESSAGES  # noqa: E402
from src.profiling.data_profiler import profile_dataframe  # noqa: E402
from src.profiling.schema_mapper import map_schema  # noqa: E402
from src.ui import plotly_charts  # noqa: E402
from src.ui.chat_panel import _build_result_chart  # noqa: E402
from tests.plotly_json_support import record_plotly_json_engines  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
LABELS = ["Café Ünïcode", "日本語店", "emoji 🚀", "<script>x</script>", 'quote "q" \\ back']


@pytest.fixture
def json_engines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The engine each Plotly serialization requests during the test."""
    return record_plotly_json_engines(monkeypatch)


def _uploaded_frame() -> pd.DataFrame:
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


def _dashboard_charts() -> list[ChartSpec]:
    frame = _uploaded_frame()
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


def _edge_charts() -> list[ChartSpec]:
    edge = pd.DataFrame(
        {
            "when": pd.to_datetime(["2026-01-01", "2026-01-02", None]).tz_localize("UTC"),
            "value": [np.int64(2**53 + 1), np.nan, -0.0],
            "label": ["α", None, "z"],
        }
    )
    figures = [
        go.Figure(go.Bar(x=edge["label"], y=edge["value"])),
        go.Figure(go.Scatter(x=edge["when"], y=edge["value"])),
        go.Figure(go.Scatter(x=[1, 2, 3], y=[float("inf"), float("-inf"), float("nan")])),
        go.Figure(go.Bar(x=np.array(["a", "b"]), y=np.array([0.1, 1 / 3], dtype=np.float32))),
    ]
    return [
        ChartSpec(title=f"edge {index}", chart_type="edge", description="", figure=figure)
        for index, figure in enumerate(figures)
    ]


def _chat_result() -> pd.DataFrame:
    return pd.DataFrame(
        {"merchant": [*LABELS, None], "total": [1.5, np.nan, -0.0, 2.0**53 + 1, 1e12, 7.25]}
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        app_data_dir=tmp_path,
        sqlite_db_path=tmp_path / "sqlite" / "app.db",
        gemini_api_key=None,
        gemini_model="gemini-2.5-flash",
        embedding_model="all-MiniLM-L6-v2",
    )


# AppTest runs these functions as standalone scripts without this module's imports, so they import
# what they use. Their annotations are strings because Python 3.12 evaluates annotations when the
# function is defined, where ``Any`` does not exist.
def _dashboard_script(chart_specs: "list[Any]") -> None:  # noqa: UP037
    from src.ui.dashboard import _render_charts

    _render_charts(chart_specs)


def _chat_script(settings: "Any") -> None:  # noqa: UP037
    from src.ui.chat_panel import render_chat_panel

    render_chat_panel(settings=settings)


def _plain_streamlit_script(figures: "list[Any]") -> None:  # noqa: UP037
    import streamlit as st

    for figure in figures:
        st.plotly_chart(figure, use_container_width=True)


def _specs(app: AppTest) -> list[dict[str, Any]]:
    assert not app.exception, app.exception
    return [json.loads(element.proto.spec) for element in app.get("plotly_chart")]


def _run_dashboard(chart_specs: list[ChartSpec]) -> list[dict[str, Any]]:
    app = AppTest.from_function(_dashboard_script, kwargs={"chart_specs": chart_specs})
    return _specs(app.run(timeout=60))


def _run_chat(tmp_path: Path) -> list[dict[str, Any]]:
    app = AppTest.from_function(_chat_script, kwargs={"settings": _settings(tmp_path)})
    app.session_state[CHAT_MESSAGES] = [
        {"role": "assistant", "content": "Result", "sql": "SELECT 1", "dataframe": _chat_result()}
    ]
    return _specs(app.run(timeout=60))


def _stdlib_spec(figure: go.Figure) -> dict[str, Any]:
    # What Streamlit sends, serialized directly by Plotly's standard-library engine.
    payload: dict[str, Any] = json.loads(pio.to_json(figure, validate=False, engine="json"))
    return payload


def test_plain_streamlit_plotly_chart_requests_auto(json_engines: list[str]) -> None:
    # Control: the spy sees Streamlit's own serialization request "auto" without the helper.
    specs = _specs(
        AppTest.from_function(
            _plain_streamlit_script, kwargs={"figures": [_edge_charts()[0].figure]}
        ).run(timeout=60)
    )
    assert len(specs) == 1
    assert json_engines == ["auto"]


def test_dashboard_charts_request_the_stdlib_engine(json_engines: list[str]) -> None:
    charts = _dashboard_charts() + _edge_charts()

    specs = _run_dashboard(charts)

    assert len(specs) == len(charts)
    serialized = json.dumps(specs, ensure_ascii=False)
    assert "日本語店" in serialized and "emoji 🚀" in serialized
    assert json_engines == ["json"] * len(charts)


def test_chat_result_chart_requests_the_stdlib_engine(
    json_engines: list[str], tmp_path: Path
) -> None:
    specs = _run_chat(tmp_path)

    assert len(specs) == 1
    assert "日本語店" in json.dumps(specs, ensure_ascii=False)
    assert json_engines == ["json"]


def test_both_call_sites_request_auto_when_the_helper_falls_back(
    json_engines: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Control: with the helper's engine set back to Plotly's default, the same paths request
    # "auto", so the two tests above would fail if a call site bypassed the stdlib engine.
    monkeypatch.setattr(plotly_charts, "STDLIB_JSON_ENGINE", "auto")

    _run_dashboard(_edge_charts()[:1])
    dashboard_engines = list(json_engines)
    _run_chat(tmp_path)

    assert dashboard_engines == ["auto"]
    assert json_engines == ["auto", "auto"]


def test_dashboard_specs_match_plotly_stdlib_serialization() -> None:
    charts = _dashboard_charts() + _edge_charts()

    specs = _run_dashboard(charts)

    assert {chart.chart_type for chart in charts} >= {"line", "histogram", "bar", "scatter"}
    for chart, spec in zip(charts, specs, strict=True):
        assert spec == _stdlib_spec(chart.figure), chart.title


def test_chat_spec_matches_plotly_stdlib_serialization(tmp_path: Path) -> None:
    figure = _build_result_chart(_chat_result())
    assert figure is not None

    assert _run_chat(tmp_path) == [_stdlib_spec(figure)]


def test_the_default_engine_is_restored_after_rendering() -> None:
    before = pio.json.config.default_engine

    _run_dashboard(_edge_charts()[:1])

    assert pio.json.config.default_engine == before


def test_the_default_engine_is_restored_when_rendering_raises() -> None:
    before = pio.json.config.default_engine

    with pytest.raises(RuntimeError), plotly_charts.stdlib_plotly_json():
        assert pio.json.config.default_engine == "json"
        raise RuntimeError("render failed")

    assert pio.json.config.default_engine == before


def test_concurrent_renders_take_turns() -> None:
    first_inside = threading.Event()
    release_first = threading.Event()
    second_inside = threading.Event()
    engines: list[str] = []

    def first() -> None:
        with plotly_charts.stdlib_plotly_json():
            first_inside.set()
            release_first.wait(timeout=10)
            engines.append(pio.json.config.default_engine)

    def second() -> None:
        with plotly_charts.stdlib_plotly_json():
            second_inside.set()

    one = threading.Thread(target=first)
    one.start()
    assert first_inside.wait(timeout=10)
    two = threading.Thread(target=second)
    two.start()

    # The second session cannot enter, and so cannot restore the default, while the first renders.
    assert not second_inside.wait(timeout=0.2)
    release_first.set()
    one.join(timeout=10)
    two.join(timeout=10)

    assert second_inside.is_set()
    assert engines == ["json"]


def _plotly_chart_calls(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "plotly_chart"
    ]


def test_every_streamlit_chart_goes_through_the_helper() -> None:
    helper = REPO_ROOT / "src" / "ui" / "plotly_charts.py"
    sources = [REPO_ROOT / "app.py", *sorted((REPO_ROOT / "src").rglob("*.py"))]

    direct = {
        str(path.relative_to(REPO_ROOT)): lines
        for path in sources
        if path != helper and (lines := _plotly_chart_calls(path))
    }

    assert direct == {}
    assert _plotly_chart_calls(helper)
