"""Scripted investigation APIs for the UI-6b (#155) browser journeys. NOT a live model.

``build_scripted_app`` enables investigation routing and injects the same bounded, test-only
planning and execution adapters as ``tests/test_api_investigations.py``; everything else (routing,
planning admission, approval, the SQL gateway, jobs, cancellation, persistence, restart
reconciliation) is the real production code. ``build_production_app`` enables routing with no
injected adapters, exactly as production is configured until PROD-1 (#198), so planning must fail
closed as ``metering_unbounded``.

What a run proves: the browser and API wiring of the investigation workflow. What it cannot prove:
that any production model is supported. The browser harness and fresh-process acceptance test
mount these factories. Deployment images and default configuration exclude them.

The ordinary model client records every call as one content-free line in ``model-calls.log`` in
the data directory, so a journey can prove that no model was called.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

from fastapi import FastAPI

from apps.api.investigations import ExecutionProvider, PlanningProvider
from apps.api.main import create_app
from config.settings import Settings
from src.llm.base import LLMGenerationError, LLMResponse
from src.orchestration.tool_gateway import SCRIPTED_EXECUTION_ADMISSION
from tests.e2e.retail_app import ScriptedRetailEmbedder
from tests.investigation_critique_fakes import churn_v7_response
from tests.investigation_execution_fakes import RoutedAdapter
from tests.investigation_fixtures import plan_of, sql_task
from tests.investigation_planning_fakes import ENVELOPE, ScriptedDeadlineAdapter, evidence, pricing
from tests.investigation_report_fakes import NARRATIVE_MAX_INPUT, churn_adapter
from tests.test_api_auth import TEST_ENCRYPTION_KEY
from tests.test_investigation_sql_gateway import GOOD_SQL
from tests.test_investigation_tool_gateway import EXACT_BOUND, EXACT_ENVELOPE, MAX_INPUT
from tests.test_subscription_churn_cases import _TermEmbedder

MODEL_CALL_LOG = "model-calls.log"
CHECKPOINT_ADAPTER_LOG = "checkpoint-adapters.log"


def _data_root() -> Path:
    return Path(os.environ.get("E2E_DATA_DIR", "work/e2e-investigation-data")).resolve()


@dataclass(frozen=True)
class _ScriptedRecipientSettings(Settings):
    """Consent names the scripted execution adapter, as a reviewed provider would be named."""

    def hosted_recipients(self) -> tuple[str, ...]:
        recipients = super().hosted_recipients()
        extra = EXACT_BOUND.data_recipient
        return recipients if extra is None or extra in recipients else (*recipients, extra)


class RecordingLLM:
    """The ordinary question model. No investigation journey should reach it."""

    provider = "scripted-investigation-e2e"
    model = "scripted-investigation-e2e-v1"
    configured = True

    def __init__(self, root: Path) -> None:
        self._log = root / MODEL_CALL_LOG

    def generate(self, prompt: str) -> LLMResponse:
        self._log.parent.mkdir(parents=True, exist_ok=True)
        with self._log.open("a", encoding="utf-8") as handle:
            handle.write("call\n")  # content-free: the prompt is never written
        raise LLMGenerationError("The investigation journeys never call the ordinary model.")


class ScriptedInvestigationAdapters:
    """One SQL task owned by the SQL analyst; its SQL pauses for a statement-level decision."""

    def __init__(self) -> None:
        self.plan = plan_of(sql_task("trend", fields=("quarter", "churned")))

    def planning(self) -> PlanningProvider:
        text = json.dumps({"plan": self.plan.model_dump(mode="json"), "missing_information": []})
        return PlanningProvider(
            adapter=ScriptedDeadlineAdapter(answers=[text]),
            evidence=evidence(),
            pricing=pricing(),
            envelope=ENVELOPE,
        )

    def execution(self) -> ExecutionProvider:
        # A new adapter per run, so every journey's statement is the first scripted answer.
        return ExecutionProvider(
            llm_client=RoutedAdapter(script=[GOOD_SQL]),
            envelope=EXACT_ENVELOPE,
            max_input_tokens_per_call=MAX_INPUT,
            scripted_admission=SCRIPTED_EXECUTION_ADMISSION,
        )


class ScriptedChurnReportAdapters:
    """UI-6c: the INV-7 churn plan on the real sample data, under the same scripted reviews.

    The findings draft seeds the memo's Enterprise claim, so the critique records a document
    contradiction, and the Critic asks for a stratification the plan approval does not authorize.
    The narrative is scripted out, so the report is the deterministic fallback. It produces a real
    verified report with hypotheses, measurements, citations, and critic findings. It says nothing
    about a production model.
    """

    def planning(self) -> PlanningProvider:
        return PlanningProvider(
            adapter=ScriptedDeadlineAdapter(answers=[churn_v7_response()]),
            evidence=evidence(),
            pricing=pricing(),
            envelope=ENVELOPE,
        )

    def execution(self) -> ExecutionProvider:
        return ExecutionProvider(
            llm_client=churn_adapter(),
            envelope=EXACT_ENVELOPE,
            max_input_tokens_per_call=NARRATIVE_MAX_INPUT,
            scripted_admission=SCRIPTED_EXECUTION_ADMISSION,
        )


class _CheckpointAdapters(ScriptedInvestigationAdapters):
    def __init__(self, root: Path) -> None:
        super().__init__()
        self._log = root / CHECKPOINT_ADAPTER_LOG

    def planning(self) -> PlanningProvider:
        with self._log.open("a", encoding="utf-8") as sink:
            sink.write("plan\n")
        return super().planning()

    def execution(self) -> ExecutionProvider:
        with self._log.open("a", encoding="utf-8") as sink:
            sink.write("execute\n")
        return super().execution()


def _settings(root: Path, settings_type: type[Settings]) -> Settings:
    return settings_type(
        app_data_dir=root,
        sqlite_db_path=root / "sqlite" / "app.db",
        gemini_api_key="scripted-not-a-credential",
        gemini_model=RecordingLLM.model,
        embedding_model="deterministic-scripted",
        api_auth_mode="local",
        local_only_mode=False,
        durable_metadata=True,
        investigation_routing_enabled=True,
        rate_limit_messages=1_000,
        rate_limit_tabular_uploads=1_000,
        rate_limit_document_indexes=1_000,
        rate_limit_analyses=1_000,
    )


def build_scripted_app() -> FastAPI:
    root = _data_root()
    return create_app(
        settings=_settings(root, _ScriptedRecipientSettings),
        embedder_factory=lambda _model: ScriptedRetailEmbedder(),
        llm_client_factory=lambda _settings: RecordingLLM(root),
        investigation_adapters=ScriptedInvestigationAdapters(),
    )


def build_checkpoint_app() -> FastAPI:
    """Serve the fresh-process checkpoint journey with a synthetic key and scripted adapters."""
    root = _data_root()
    return create_app(
        settings=replace(
            _settings(root, _ScriptedRecipientSettings),
            sqlite_encryption_key=TEST_ENCRYPTION_KEY,
            investigation_durable_checkpoints=True,
        ),
        embedder_factory=lambda _model: ScriptedRetailEmbedder(),
        llm_client_factory=lambda _settings: RecordingLLM(root),
        investigation_adapters=_CheckpointAdapters(root),
    )


def build_scripted_report_app() -> FastAPI:
    root = _data_root()
    return create_app(
        settings=_settings(root, _ScriptedRecipientSettings),
        embedder_factory=lambda _model: _TermEmbedder(),
        llm_client_factory=lambda _settings: RecordingLLM(root),
        investigation_adapters=ScriptedChurnReportAdapters(),
    )


def build_openai_consent_app() -> FastAPI:
    """OpenAI selected and "activated" with placeholder values, so its notice is the current one.

    The placeholder key is never sent: nothing is reviewed, so admission still leaves production's
    ``FailClosedAdapters`` in place, which is exactly what the browser journey must show.
    """
    root = _data_root()
    return create_app(
        settings=replace(
            _settings(root, Settings),
            investigation_model_provider="openai_responses",
            investigation_model_activation=True,
            openai_api_key="offline-test-placeholder-not-a-credential",
            investigation_model_snapshot="test-model-2099-01-01",
            investigation_model_review="browser-journey-placeholder",
        ),
        embedder_factory=lambda _model: ScriptedRetailEmbedder(),
        llm_client_factory=lambda _settings: RecordingLLM(root),
    )


def build_production_app() -> FastAPI:
    root = _data_root()
    return create_app(
        settings=_settings(root, Settings),
        embedder_factory=lambda _model: ScriptedRetailEmbedder(),
        llm_client_factory=lambda _settings: RecordingLLM(root),
    )
