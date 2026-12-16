"""#262: no new transmission after revocation, including provider retries and token counts."""

from __future__ import annotations

from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.api.main import create_app
from src.documents.retriever import DocumentRetriever
from src.llm.base import LLMConfigurationError
from src.llm.dispatch import AuthorizedClient
from src.llm.fallback import FallbackLLMClient
from src.llm.gemini_client import GeminiClient
from src.llm.providers import AnthropicClient, ModelTiers
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.investigation_fixtures import document_task, plan_of
from tests.test_api_features import FakeEmbedder, FakeLLM
from tests.test_api_investigations import (
    QUESTION,
    ScriptedAdapters,
    _approve,
    _create,
    _proposal,
    _status,
    _until,
)
from tests.test_document_index_callers import KEY, Deployment, _upload_documents
from tests.test_document_index_revocation import RecordingLLM


@pytest.mark.parametrize("provider", ["gemini", "anthropic", "fallback"])
def test_withdrawal_after_first_attempt_stops_retransmission(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    backup = RecordingLLM()

    def check() -> None:
        if sent:
            raise PermissionError("revoked")

    def gemini(**kwargs: Any) -> None:
        sent.append(kwargs["contents"])
        raise RuntimeError("429")

    def http(request: httpx.Request) -> httpx.Response:
        sent.append("evidence")
        return httpx.Response(503)

    monkeypatch.setattr("src.llm.gemini_client.sleep", lambda _: None)
    client: Any
    if provider == "gemini":
        sdk = SimpleNamespace(models=SimpleNamespace(generate_content=gemini))
        client = GeminiClient("fake", "test", client_factory=lambda **_: sdk)
    else:
        client = AnthropicClient(
            "fake",
            ModelTiers("test"),
            transport=httpx.MockTransport(http),
            sleeper=lambda _: None,
            max_retries=0 if provider == "fallback" else 1,
        )
        if provider == "fallback":
            client = FallbackLLMClient([client, backup])
    with pytest.raises(LLMConfigurationError, match="dispatch"):
        AuthorizedClient(client, check).generate("evidence")
    assert sent == ["evidence"]
    assert not backup.prompts


@pytest.mark.parametrize(
    ("backend", "key", "change"),
    [
        ("sqlite", None, "withdraw"),
        ("sqlite", KEY, "withdraw"),
        ("sqlite", KEY, "reset"),
        ("sqlite", None, "control"),
    ],
    # SEC-2 S5: the former ``chroma`` row repeated ``plaintext`` on a backend that now fails
    # closed at startup; legacy Chroma collections are refused before retrieval.
    ids=["plaintext", "encrypted", "generation", "positive-control"],
)
def test_investigation_rechecks_before_count_and_generation(
    backend: str, key: bytes | None, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = Deployment("inv_dispatch", key, investigation_routing_enabled=True)
    adapters = ScriptedAdapters(plan_of(document_task("pricing")))
    app = create_app(
        settings=replace(d.settings, document_index_backend=backend),
        embedder_factory=lambda _: FakeEmbedder(),
        llm_client_factory=lambda _: FakeLLM(),
        telemetry_sink=d.telemetry,
        audit_sink=d.audit,
        investigation_adapters=adapters,
    )
    ready, release = Event(), Event()
    retrieve = DocumentRetriever.retrieve
    counts: list[str] = []
    count = adapters.llm.count_input_tokens

    def counted(prompt: str) -> int:
        counts.append(prompt)
        return count(prompt)

    def paused(self: DocumentRetriever, **kwargs: Any) -> Any:
        result = retrieve(self, **kwargs)
        assert result.chunks
        ready.set()
        assert release.wait(30)
        return result

    monkeypatch.setattr(adapters.llm, "count_input_tokens", counted)
    with TestClient(app) as client:
        workspace_id, old_id, _ = _proposal(client)
        repository = app.state.repository
        previous = repository.get_conversation(old_id, LOCAL_DEV_TENANT_ID)
        collection_id = _upload_documents(client, workspace_id)["id"]
        conversation = client.post(
            f"/api/v1/workspaces/{workspace_id}/conversations",
            json={"dataset_id": previous.dataset_id, "document_collection_id": collection_id},
        ).json()["id"]
        message = client.post(
            f"/api/v1/conversations/{conversation}/messages", json={"question": QUESTION}
        ).json()["id"]
        investigation_id = _create(client, conversation, message).json()["id"]
        plan = _until(client, investigation_id, _status("awaiting_plan_approval", "failed"))
        assert plan["status"] == "awaiting_plan_approval", plan
        monkeypatch.setattr(DocumentRetriever, "retrieve", paused)
        try:
            assert _approve(client, plan).status_code == 200
            assert ready.wait(15), "investigation never retrieved evidence"
            if change == "withdraw":
                assert client.delete(f"/api/v1/workspaces/{workspace_id}/consent").is_success
            elif change == "reset":
                repository.get_document_collection(
                    collection_id, LOCAL_DEV_TENANT_ID
                ).retriever.clear()
        finally:
            release.set()
        end = _until(client, investigation_id, _status("failed", "cancelled", "completed"))
        if change == "control":
            assert counts and adapters.llm.prompts
            assert "Transactions over 50" in counts[0]
        else:
            assert end["status"] in {"failed", "cancelled"}
            assert not counts and not adapters.llm.prompts
