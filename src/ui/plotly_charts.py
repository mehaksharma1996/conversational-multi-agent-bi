"""Render Plotly charts in Streamlit with the standard-library JSON engine (#243).

Streamlit 1.68 ``st.plotly_chart`` builds the browser payload with
``plotly.io.to_json(figure, validate=False)``. It passes no JSON engine and has no parameter for
one, so Plotly uses ``plotly.io.json.config.default_engine``. Plotly's default, ``"auto"``, picks
orjson whenever it can import it. orjson 3.12.0 had unpatched serializer advisories
(PYSEC-2026-4403 to PYSEC-2026-4406), and chart labels and values come from uploaded datasets.
orjson is no longer installed; this helper stays so a future transitive orjson cannot be
selected silently.

Streamlit has no per-call option, so ``render_plotly_chart`` sets Plotly's documented
``default_engine`` to the standard-library ``"json"`` engine for that call only, then puts back the
previous value. A lock makes concurrent Streamlit sessions take turns, so one session cannot
restore ``"auto"`` while another is still rendering. Other code in the process that serializes a
figure during that window also gets ``"json"``, which is harmless. The API sets the engine at its
own call site (``apps/api/serializers.py``) and does not depend on this module.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import plotly.io as pio
import streamlit as st
from plotly.graph_objects import Figure

STDLIB_JSON_ENGINE = "json"

_ENGINE_LOCK = threading.Lock()


@contextmanager
def stdlib_plotly_json() -> Iterator[None]:
    """Use Plotly's standard-library JSON engine inside the block, then restore the default."""
    with _ENGINE_LOCK:
        previous = pio.json.config.default_engine
        pio.json.config.default_engine = STDLIB_JSON_ENGINE
        try:
            yield
        finally:
            pio.json.config.default_engine = previous


def render_plotly_chart(figure: Figure) -> None:
    """Render ``figure`` with ``st.plotly_chart``, serialized without orjson."""
    with stdlib_plotly_json():
        st.plotly_chart(figure, use_container_width=True)
