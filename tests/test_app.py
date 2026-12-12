"""Minimal Streamlit integration test."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

# Streamlit is an optional, developer-only environment (requirements-streamlit.lock); these UI
# tests run there and in the CI streamlit-dev job, and skip in the production environment.
pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


def test_initial_application_render_has_no_exceptions() -> None:
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    app = AppTest.from_file(app_path).run(timeout=30)

    assert not app.exception
    assert app.title[0].value == "Conversational Business Intelligence Workbench"

    rerun = app.run(timeout=30)
    assert not rerun.exception
    assert rerun.title[0].value == "Conversational Business Intelligence Workbench"


def _record_calls(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, label: str, calls: list[str]
) -> None:
    real: Callable[..., Any] = getattr(owner, name)

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(label)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, spy)


@pytest.fixture
def startup_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record app configuration, graph construction, and LangSmith client construction."""
    import langgraph.graph
    import langsmith

    import config.settings

    calls: list[str] = []
    _record_calls(monkeypatch, config.settings, "get_settings", "settings", calls)
    _record_calls(monkeypatch, langgraph.graph.StateGraph, "__init__", "graph", calls)
    _record_calls(monkeypatch, langsmith.Client, "__init__", "langsmith-client", calls)
    return calls


def test_tracing_settings_stop_the_app_before_configuration_graphs_or_clients(
    monkeypatch: pytest.MonkeyPatch, startup_calls: list[str]
) -> None:
    canary = "yes-canary-7f3a"
    monkeypatch.setenv("LANGSMITH_TRACING", canary)
    monkeypatch.setenv("LANGCHAIN_RUNS_ENDPOINTS", f'{{"https://{canary}.invalid": "key"}}')

    app = AppTest.from_file(APP_PATH).run(timeout=30)

    assert app.exception
    message = app.exception[0].message
    assert "LANGSMITH_TRACING" in message and "LANGCHAIN_RUNS_ENDPOINTS" in message
    assert canary not in message
    assert not app.title
    assert startup_calls == []


def test_control_the_same_spies_see_a_normal_start(
    monkeypatch: pytest.MonkeyPatch, startup_calls: list[str]
) -> None:
    from langsmith.utils import tracing_is_enabled

    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.delenv("LANGCHAIN_RUNS_ENDPOINTS", raising=False)

    app = AppTest.from_file(APP_PATH).run(timeout=30)

    assert not app.exception
    assert "settings" in startup_calls
    assert "langsmith-client" not in startup_calls
    assert tracing_is_enabled() is False
