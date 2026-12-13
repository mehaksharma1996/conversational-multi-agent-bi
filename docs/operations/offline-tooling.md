# Dotenv-isolated offline tooling

Offline Python tools that import the application or ChromaDB run their sensitive imports in a
child process whose working directory is a newly created empty temporary directory. The launcher
sets `PYTHON_DOTENV_DISABLED=1`, prepends the repository root to `PYTHONPATH`, preserves other
explicit environment variables, and passes commands as argument lists with `shell=False`.

This two-part boundary is necessary because the application's explicit runtime dotenv loader honors
`PYTHON_DOTENV_DISABLED`, while ChromaDB 1.5.x uses Pydantic Settings to look for `.env` relative to
the current working directory and does not honor that flag.

Use these protected entry points:

```powershell
python -m scripts.run_pytest
python -m scripts.run_pytest --target tests/test_settings.py -q
python -m scripts.run_evaluations
python -m scripts.generate_openapi
python -m scripts.run_benchmarks --quick
python -m tests.e2e.workflow_baseline_runner
python -m tests.e2e.investigation_trace_runner
python -m scripts.check_all
```

`scripts.check_all` runs its pytest and deterministic-evaluation children through the same
boundary. OpenAPI generation, evaluations, benchmarks, investigation tracing, and the workflow-baseline CLI re-exec
themselves before importing application or ChromaDB modules. Relative input and output paths on
those CLIs are resolved against the directory from which the command was invoked.

An arbitrary `python -m pytest` command is **not** globally protected. Use
`python -m scripts.run_pytest`; pass each focused file or directory with `--target`. Likewise,
importing these modules into an already-running Python process does not retroactively isolate that
process. Runtime Streamlit, FastAPI, MCP, and explicitly enabled live-provider commands retain
their existing configuration behavior.

Application settings and the FastAPI application factory do not load dotenv during import. The
supported FastAPI, Streamlit, and MCP launchers load the repository-root `.env` explicitly before
constructing application state, without overriding existing process environment variables. The old
`apps.api.main:app` and `from apps.api import app` compatibility paths were removed; use
`uvicorn --factory apps.api.runtime:create_runtime_app` or import `create_app` for dependency-injected
construction.

ChromaDB 1.5.9 still constructs a global Pydantic Settings object during its initial package import.
Lazy repository imports prevent unnecessary reads. The client's own settings read no environment,
dotenv, or secrets source at all (`src/documents/vector_store.py`), but that cannot disable the
third-party package-global access. Arbitrary direct ChromaDB
imports from a directory containing `.env` are outside the protected contract.

The boundary never opens, copies, renames, or deletes the repository's `.env`. Regression tests
install a pre-import audit hook that rejects any attempted open of a file named `.env`, including
the independent ChromaDB/Pydantic path.

## External tracing and entry points

`config/tracing_guard.py` refuses LangSmith/LangChain tracing settings and disables tracing
process-wide. It runs where a process could first build a graph or a tracing client. This table is
the audit of every runnable entry point (2026-12-11, LangSmith 0.14.1 and 0.16.12, LangGraph 1.2.12,
langchain-core 1.6.5). "Loads" means modules present after importing the entry module in a clean
subprocess.

| Entry point | Loads LangGraph/LangSmith | Builds a graph or the API | Protection |
|---|---|---|---|
| `apps.api.runtime` / `create_app` (uvicorn) | Yes | API | Guard in `create_app` |
| `app.py` (Streamlit) | Yes, after the guard | Question graph per question | Guard before configuration and `import streamlit` (executable test in `tests/test_app.py`) |
| `python -m apps.mcp` | No (the guard imports `langsmith`) | No graph; SQL and retrieval only | Guard in `main()` before the server import |
| `scripts.run_evaluations`, `scripts.run_live_demo_eval` | Yes, at import | Question and investigation graphs; the API through `create_app` | Guard in `QuestionOrchestrator._build_graph`, `InvestigationGraphBuilder.compile`, and `create_app` |
| `scripts.run_benchmarks`, `scripts.run_judge` | No | No graph (analytics and retrieval; one judge call per item through the provider factory) | Not applicable: no tracing-capable library is loaded |
| `scripts.generate_openapi`, `tests/e2e/*` runners and demo | Some at import | API or graphs | `create_app` or the graph builders |
| `scripts.prod1_live_smoke` | No | No; one bounded provider call | Not applicable: no tracing-capable library |
| `scripts.audit_maintenance`, `scripts.verify_audit`, `scripts.workspace_backup`, `scripts.migrate_postgres` | No | No | Not applicable. They read audit records or workspace files, but load no tracing-capable library and so have no tracing path |
| Tooling (`check_all`, `run_pytest`, `ci_triage`, `issue_context`, `agent_handoff`, generators, `prefetch_model`, `prompt_registry`, `check_*`, `compose_smoke`, `measure_limits`, `sync_agent_skills`, `run_issue`) | No | No | Not applicable |

Every graph in first-party code is built through one of the two guarded builders
(`investigation_execution` and `investigation_proposal` compile through
`InvestigationGraphBuilder`), so a new runner that executes a graph is covered without its own call.

**Residual limits.** The guard is a process setting, not a sandbox. Code in the same process can
still turn tracing on with supported APIs: `langsmith.tracing_context(enabled=True)`,
`langchain_core.tracers.context.tracing_v2_enabled()`, a parent run tree (`@traceable`,
`langsmith.trace()`, or distributed-trace headers passed to `tracing_context(parent=...)`), a
`LangChainTracer` passed as a callback, a later `langsmith.configure(enabled=True)`, or direct
`langsmith.Client`/`RunTree` posts, which send regardless of the switch. First-party code passes no
callbacks or run trees into graph runs and imports none of these APIs; a test enforces the imports.
The installed LangGraph and langchain-core set a tracing parent only when a run is already being
traced. The LangSmith pytest plugin is installed with the test dependencies; it records results only
for tests marked `@pytest.mark.langsmith`, and none is.
