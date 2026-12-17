"""External LangSmith/LangChain tracing is refused and disabled (H3).

A LangSmith tracer would send graph state (questions, SQL, result rows, document text) off the
host. These tests pin the fail-closed validation, the process-wide disablement, the entry
points, and the absence of first-party code that could re-enable tracing.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TypedDict

import langsmith._internal._context as langsmith_context
import pytest
from langchain_core.callbacks.manager import CallbackManager
from langchain_core.tracers.langchain import LangChainTracer
from langgraph.graph import END, START, StateGraph
from langsmith.utils import get_env_var, tracing_is_enabled

from config import tracing_guard
from config.tracing_guard import (
    GUARDED_VARIABLES,
    ExternalTracingConfigurationError,
    enforce_local_only_tracing,
    external_tracing_variables,
)

ROOT = Path(__file__).resolve().parents[1]
CANARY = "true-sk-canary-0123456789"
ALIASES = [
    "LANGSMITH_TRACING",
    "LANGSMITH_TRACING_V2",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_OTEL_ENABLED",
    "LANGCHAIN_OTEL_ENABLED",
    "LANGSMITH_OTEL_ONLY",
    "LANGCHAIN_OTEL_ONLY",
    "LANGCHAIN_HANDLER",
    "LANGSMITH_RUNS_ENDPOINTS",
    "LANGCHAIN_RUNS_ENDPOINTS",
]


@pytest.fixture(autouse=True)
def isolated_tracing_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start from no tracing variables and restore langsmith's switches afterwards.

    ``langsmith.configure`` sets both a process global and a context variable, and earlier tests
    in the session (any ``create_app`` or graph build) have already called the guard.
    """
    for name in GUARDED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(langsmith_context, "_GLOBAL_TRACING_ENABLED", None)
    token = langsmith_context._TRACING_ENABLED.set(None)
    get_env_var.cache_clear()
    yield
    langsmith_context._TRACING_ENABLED.reset(token)
    get_env_var.cache_clear()


def test_every_alias_the_installed_libraries_read_is_guarded() -> None:
    assert set(ALIASES) == set(GUARDED_VARIABLES)


@pytest.mark.parametrize("name", ALIASES)
@pytest.mark.parametrize("value", ["true", "TRUE", " 1 ", "yes", "local", CANARY])
def test_enabling_values_are_refused_without_echoing_them(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ExternalTracingConfigurationError) as raised:
        enforce_local_only_tracing()

    message = str(raised.value)
    assert name in message
    assert CANARY not in message


@pytest.mark.parametrize("name", ["LANGSMITH_RUNS_ENDPOINTS", "LANGCHAIN_RUNS_ENDPOINTS"])
def test_any_remote_run_destination_is_refused(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, '{"https://tracing.example": "' + CANARY + '"}')

    with pytest.raises(ExternalTracingConfigurationError) as raised:
        enforce_local_only_tracing()

    assert CANARY not in str(raised.value)
    assert "tracing.example" not in str(raised.value)


@pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", "off", "", "  "])
def test_explicitly_disabled_values_are_accepted(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ALIASES:
        if "RUNS_ENDPOINTS" not in name:
            monkeypatch.setenv(name, value)

    enforce_local_only_tracing()

    assert tracing_is_enabled() is False


def test_unrelated_langsmith_settings_alone_are_inert(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", CANARY)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://tracing.example")

    enforce_local_only_tracing()

    assert tracing_is_enabled() is False


def test_the_guard_reports_names_from_an_explicit_mapping() -> None:
    assert external_tracing_variables({"LANGCHAIN_TRACING_V2": "true", "OTHER": "true"}) == [
        "LANGCHAIN_TRACING_V2"
    ]


def test_global_disablement_wins_over_a_later_environment_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enforce_local_only_tracing()
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    get_env_var.cache_clear()

    assert tracing_is_enabled() is False
    manager = CallbackManager.configure()
    assert not any(isinstance(handler, LangChainTracer) for handler in manager.handlers)


def test_control_without_the_guard_the_environment_attaches_a_tracer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key-not-used")
    get_env_var.cache_clear()

    manager = CallbackManager.configure()

    assert any(isinstance(handler, LangChainTracer) for handler in manager.handlers)


class _State(TypedDict):
    total: int


def test_a_graph_run_after_the_guard_creates_no_langsmith_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langsmith import Client

    calls: list[str] = []

    def refuse(self: Any, *args: Any, **kwargs: Any) -> None:
        calls.append("langsmith")
        raise AssertionError("LangSmith client used")

    for method in ("create_run", "update_run", "batch_ingest_runs", "multipart_ingest"):
        monkeypatch.setattr(Client, method, refuse, raising=False)
    enforce_local_only_tracing()
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    get_env_var.cache_clear()

    graph = StateGraph(_State)
    graph.add_node("double", lambda state: {"total": operator.mul(state["total"], 2)})
    graph.add_edge(START, "double")
    graph.add_edge("double", END)

    assert graph.compile().invoke({"total": 21}) == {"total": 42}
    assert calls == []


def test_a_failed_disablement_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import langsmith.utils

    monkeypatch.setattr(langsmith.utils, "tracing_is_enabled", lambda *_: True)

    with pytest.raises(ExternalTracingConfigurationError):
        tracing_guard.enforce_local_only_tracing()


def test_the_api_factory_refuses_external_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.main import create_app

    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")

    with pytest.raises(ExternalTracingConfigurationError):
        create_app()


def test_the_mcp_entry_point_refuses_before_importing_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import apps.mcp.__main__ as mcp_main

    monkeypatch.setattr(mcp_main, "load_runtime_dotenv", lambda: False)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")

    with pytest.raises(ExternalTracingConfigurationError):
        mcp_main.main()


def test_the_question_graph_refuses_before_it_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.orchestration.langgraph_orchestrator as orchestrator_module
    from src.orchestration.langgraph_orchestrator import QuestionOrchestrator

    built: list[str] = []
    real_state_graph = orchestrator_module.StateGraph

    def recording_state_graph(*args: Any, **kwargs: Any) -> Any:
        built.append("StateGraph")
        return real_state_graph(*args, **kwargs)

    monkeypatch.setattr(orchestrator_module, "StateGraph", recording_state_graph)
    monkeypatch.setenv("LANGSMITH_TRACING", CANARY)

    with pytest.raises(ExternalTracingConfigurationError) as raised:
        QuestionOrchestrator(llm_client=object())  # type: ignore[arg-type]

    assert built == []
    assert CANARY not in str(raised.value)

    # Control: the same recorder sees the graph once tracing is not requested.
    monkeypatch.delenv("LANGSMITH_TRACING")
    QuestionOrchestrator(llm_client=object())  # type: ignore[arg-type]
    assert built == ["StateGraph"]
    assert tracing_is_enabled() is False


def test_the_investigation_graph_refuses_to_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.orchestration.investigation_graph import InvestigationGraphBuilder
    from tests.test_investigation_sql_gateway import _harness as sql_harness

    builder = InvestigationGraphBuilder(sql_harness().gateway)
    builder.add_step("plan", "supervisor", lambda state: {})
    builder.add_edge(START, "plan")
    builder.add_edge("plan", END)
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", CANARY)

    with pytest.raises(ExternalTracingConfigurationError) as raised:
        builder.compile()

    assert CANARY not in str(raised.value)


def _calls(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]


def test_the_streamlit_entry_point_guards_before_importing_streamlit() -> None:
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    guard = source.index("\nenforce_local_only_tracing()")
    assert source.index("\nload_runtime_dotenv()") < guard < source.index("import streamlit")


@pytest.mark.parametrize(
    "relative",
    [
        "apps/api/main.py",
        "apps/mcp/__main__.py",
        "src/orchestration/langgraph_orchestrator.py",
        "src/orchestration/investigation_graph.py",
    ],
)
def test_graph_builders_and_entry_points_call_the_guard(relative: str) -> None:
    assert "enforce_local_only_tracing" in _calls(ROOT / relative)


FORBIDDEN = ("tracing_context", "tracing_v2_enabled", "LangChainTracer", "RunTree", "traceable")


def test_first_party_code_never_enables_tracing_itself() -> None:
    offenders = []
    for folder in ("apps", "config", "packages", "scripts", "src"):
        for path in (ROOT / folder).rglob("*.py"):
            if path == ROOT / "config" / "tracing_guard.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import | ast.ImportFrom):
                    modules = [alias.name for alias in node.names]
                    if isinstance(node, ast.ImportFrom) and node.module:
                        modules.append(node.module)
                    if any(name.split(".")[0] == "langsmith" for name in modules):
                        offenders.append(f"{path.relative_to(ROOT)}: imports langsmith")
                    if any(alias.name in FORBIDDEN for alias in node.names):
                        offenders.append(f"{path.relative_to(ROOT)}: imports a tracing hook")
    assert offenders == []
