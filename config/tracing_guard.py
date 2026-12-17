"""Fail-closed guard against external LangSmith/LangChain tracing.

LangGraph runs its callbacks through langchain-core, which attaches a LangSmith tracer whenever
tracing is enabled. A tracer would send graph inputs, outputs, and state (questions, SQL, result
rows, document text) to a LangSmith endpoint, outside the telemetry allowlist. The application
supports no external tracing, so every runtime entry point calls
:func:`enforce_local_only_tracing` after loading configuration and before any graph or
tracing-capable client is created.

The guard has two parts:

1. **Validation.** It refuses to start when a variable that enables tracing, a tracing exporter,
   or a remote run destination is set. Errors name the variables, never their values. Explicit
   ``false``, ``0``, ``no``, or ``off`` values are accepted because they disable tracing.
2. **Disablement.** It calls the supported ``langsmith.configure(enabled=False)``. That global
   setting takes precedence over environment variables in ``langsmith.utils.tracing_is_enabled``.
   It then confirms that tracing reports disabled and fails closed otherwise.

Limits: code that explicitly opens ``langsmith.tracing_context(enabled=True)``,
``langchain_core.tracers.context.tracing_v2_enabled()``, or passes a ``LangChainTracer`` as a
callback overrides the global setting. First-party code does none of these, and a test enforces
that.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

# Names langsmith (0.14 to 0.16) and langchain-core (1.x) read, in both the LANGSMITH_ and
# LANGCHAIN_ namespaces that ``langsmith.utils.get_env_var`` searches.
_ENABLING_VARIABLES = tuple(
    f"{namespace}_{name}"
    for name in ("TRACING", "TRACING_V2", "OTEL_ENABLED", "OTEL_ONLY")
    for namespace in ("LANGSMITH", "LANGCHAIN")
)
# langchain-core's removed v1 tracer: when set without v2 tracing it raises on every graph run.
_LEGACY_VARIABLES = ("LANGCHAIN_HANDLER",)
# Remote write destinations for runs ("replicas"). Any value is refused.
_DESTINATION_VARIABLES = ("LANGSMITH_RUNS_ENDPOINTS", "LANGCHAIN_RUNS_ENDPOINTS")
GUARDED_VARIABLES = _ENABLING_VARIABLES + _LEGACY_VARIABLES + _DESTINATION_VARIABLES
_DISABLED_VALUES = frozenset({"", "false", "0", "no", "off"})


class ExternalTracingConfigurationError(RuntimeError):
    """External tracing is configured, or could not be confirmed disabled."""


def external_tracing_variables(environ: Mapping[str, str] | None = None) -> list[str]:
    """Return the names (never values) of variables that would enable external tracing."""
    environment = os.environ if environ is None else environ
    offending: list[str] = []
    for name in GUARDED_VARIABLES:
        value = environment.get(name)
        if value is None:
            continue
        normalized = value.strip().casefold()
        if name in _DESTINATION_VARIABLES:
            if normalized:
                offending.append(name)
        elif normalized not in _DISABLED_VALUES:
            offending.append(name)
    return offending


def enforce_local_only_tracing(environ: Mapping[str, str] | None = None) -> None:
    """Refuse external tracing settings, then disable LangSmith tracing process-wide."""
    offending = external_tracing_variables(environ)
    if offending:
        raise ExternalTracingConfigurationError(
            "External LangSmith/LangChain tracing is not supported because it would send "
            "questions, SQL, result rows, and documents off the host. Unset or set to false: "
            + ", ".join(offending)
        )
    import langsmith
    from langsmith.utils import tracing_is_enabled

    langsmith.configure(enabled=False)
    if tracing_is_enabled() is not False:
        raise ExternalTracingConfigurationError("LangSmith tracing could not be disabled.")
