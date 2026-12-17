"""Test helpers that observe which JSON engine Plotly is asked to use, without importing orjson.

orjson is no longer installed (#243 closed by removing chromadb, its only requirer). The chart
paths still pin Plotly's standard-library ``json`` engine so a future transitive orjson cannot be
selected silently. Plotly's ``auto`` engine picks orjson whenever it can import it, so these
helpers check the engine each serialization *requests* rather than spying on orjson itself.
"""

from __future__ import annotations

import sys
from typing import Any

import plotly.io._json as plotly_json
import pytest


def record_plotly_json_engines(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the engine each Plotly serialization requests: explicit, or the process default.

    ``plotly.io.to_json`` and ``Figure.to_json`` (and Streamlit's ``plotly_chart``) look up
    ``to_json_plotly`` in ``plotly.io._json`` at call time, so the spy sees every one of them.
    ``"auto"`` means Plotly would choose orjson if it were importable.
    """
    engines: list[str] = []
    real = plotly_json.to_json_plotly

    def spy(plotly_object: Any, pretty: bool = False, engine: str | None = None) -> Any:
        engines.append(engine if engine is not None else plotly_json.config.default_engine)
        return real(plotly_object, pretty=pretty, engine=engine)

    monkeypatch.setattr(plotly_json, "to_json_plotly", spy)
    return engines


def block_orjson(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import orjson`` fail inside the test, whether or not it is installed."""
    monkeypatch.setitem(sys.modules, "orjson", None)
