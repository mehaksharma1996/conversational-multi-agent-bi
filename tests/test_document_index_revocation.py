"""SEC-2 S2: a revocation detected before evidence is sent prevents the model call (contract 10).

Each case runs the real API with a recording provider. "No evidence was
sent" means no provider prompt carried the document-answer instruction or any indexed text; the
route classifier may still have been called, because it sees only the question.

- Deletion, expiry and consent withdrawal that land before the question is admitted are observed
  at admission: the request fails, retrieval never runs and no evidence is sent.
- A deletion that lands during retrieval is observed by the retriever's generation check: the
  retired index answers nothing, and the answer path refuses before the model call.

Offline and deterministic; keys synthetic.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.documents.sqlite_index as sqlite_index
from src.documents.retriever import DocumentRetriever
from src.llm.base import LLMResponse
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.test_api_features import FakeLLM
from tests.test_document_index_callers import (
    KEY,
    QUESTION,
    Deployment,
    _upload_documents,
)

DOCUMENT_PROMPT = "careful document analyst"
INDEXED_TEXT = ("Transactions over 50", "escalation.")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_index, "_CACHE", None)


class RecordingLLM(FakeLLM):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(self, prompt: str) -> LLMResponse:
        self.prompts.append(prompt)
        return super().generate(prompt)

    def evidence_sent(self) -> bool:
        return any(
            DOCUMENT_PROMPT in prompt or any(text in prompt for text in INDEXED_TEXT)
            for prompt in self.prompts
        )


def _app(deployment: Deployment, llm: RecordingLLM) -> Any:
    from apps.api.main import create_app
    from tests.test_api_features import FakeEmbedder

    return create_app(
        settings=deployment.settings,
        embedder_factory=lambda _model: FakeEmbedder(),
        llm_client_factory=lambda _settings: llm,
        telemetry_sink=deployment.telemetry,
        audit_sink=deployment.audit,
    )


def _prepared(client: TestClient) -> tuple[str, str]:
    """A workspace with consent, an indexed collection and a conversation bound to it."""
    workspace_id = client.post("/api/v1/workspaces").json()["id"]
    collection = _upload_documents(client, workspace_id)
    accepted = client.put(
        f"/api/v1/workspaces/{workspace_id}/consent",
        json={"accepted": True, "notice_version": "2026-09"},
    )
    assert accepted.status_code == 200, accepted.text
    conversation = client.post(
        f"/api/v1/workspaces/{workspace_id}/conversations",
        json={"document_collection_id": collection["id"]},
    )
    assert conversation.status_code == 201, conversation.text
    return workspace_id, conversation.json()["id"]


def _ask(client: TestClient, conversation_id: str) -> Any:
    return client.post(
        f"/api/v1/conversations/{conversation_id}/messages", json={"question": QUESTION}
    )


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_control_an_admitted_question_does_send_evidence(key: bytes | None) -> None:
    """The positive control: without a revocation the same flow does reach the model."""
    deployment = Deployment(f"s2_revoke_control_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    with TestClient(_app(deployment, llm)) as client:
        _, conversation_id = _prepared(client)
        response = _ask(client, conversation_id)
        assert response.status_code == 201, response.text
    assert llm.evidence_sent()


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_consent_withdrawn_before_the_question_sends_no_evidence(key: bytes | None) -> None:
    deployment = Deployment(f"s2_revoke_consent_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    with TestClient(_app(deployment, llm)) as client:
        workspace_id, conversation_id = _prepared(client)
        withdrawn = client.delete(f"/api/v1/workspaces/{workspace_id}/consent")
        assert withdrawn.status_code == 200, withdrawn.text
        response = _ask(client, conversation_id)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "gemini_consent_required"
    assert llm.prompts == []


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_workspace_deleted_before_the_question_sends_no_evidence(key: bytes | None) -> None:
    deployment = Deployment(f"s2_revoke_delete_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    with TestClient(_app(deployment, llm)) as client:
        workspace_id, conversation_id = _prepared(client)
        assert client.delete(f"/api/v1/workspaces/{workspace_id}").status_code == 204
        response = _ask(client, conversation_id)
        assert response.status_code == 404
    assert llm.prompts == []


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_expired_workspace_retires_its_index_and_sends_no_evidence(key: bytes | None) -> None:
    deployment = Deployment(f"s2_revoke_expiry_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    app = _app(deployment, llm)
    with TestClient(app) as client:
        workspace_id, conversation_id = _prepared(client)
        repository = app.state.repository
        workspace_dir = repository.workspace_dir(workspace_id, LOCAL_DEV_TENANT_ID)
        record = repository._workspaces[workspace_id]
        # Retention has run out (the record is frozen, so it is replaced, as the store does).
        repository._workspaces[workspace_id] = replace(
            record, expires_at=record.expires_at - timedelta(days=365)
        )
        before = sqlite_index.get_vector_cache().stats()["invalidations"]["retire"]

        response = _ask(client, conversation_id)

        assert response.status_code == 404
        assert not workspace_dir.exists()
        assert sqlite_index.get_vector_cache().stats()["invalidations"]["retire"] > before
    assert llm.prompts == []


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_deletion_during_retrieval_refuses_before_the_model_call(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace is deleted after admission, once retrieval has read its generation."""
    deployment = Deployment(f"s2_revoke_midway_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    app = _app(deployment, llm)
    with TestClient(app) as client:
        workspace_id, conversation_id = _prepared(client)
        repository = app.state.repository
        original = sqlite_index.SqliteDocumentStore.current_generation
        fired: list[int] = []

        def generation_then_delete(store: sqlite_index.SqliteDocumentStore) -> int:
            generation = original(store)
            if not fired:
                fired.append(generation)
                repository.delete_workspace(workspace_id, LOCAL_DEV_TENANT_ID)
            return generation

        monkeypatch.setattr(
            sqlite_index.SqliteDocumentStore, "current_generation", generation_then_delete
        )
        response = _ask(client, conversation_id)

        assert fired, "retrieval never read a generation, so the deletion never landed mid-way"
        # The deterministic refusal (contract section 6), not an unclassified server error.
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "question_could_not_be_answered_safely"
        failures = [
            event.attributes.get("document_index_failure")
            for event in deployment.telemetry.events
            if event.name == "agent.answer"
        ]
        assert failures == ["index_retired"]
        assert not llm.evidence_sent()
        for text in INDEXED_TEXT:
            assert text not in response.text


@pytest.mark.parametrize(
    ("key", "durable"),
    [(None, False), (KEY, True)],
    ids=["plaintext", "encrypted-durable"],
)
@pytest.mark.parametrize("change", ["withdraw", "delete", "expire", "unavailable", "collection"])
def test_dispatch_rechecks_after_retrieval(
    key: bytes | None, durable: bool, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pause after the last generation check with real evidence ready to send (#262).

    The dispatch recheck sits above the store, so it is backend-independent. The former
    ``chroma`` row used the same plaintext, non-durable deployment as ``plaintext``; after
    SEC-2 S5 the Chroma backend fails closed at startup and a legacy Chroma collection is
    refused before retrieval (``test_document_index_cutover``), so it can no longer reach here.
    """
    deployment = Deployment("dispatch", key, durable_metadata=durable)
    llm = RecordingLLM()
    app = _app(deployment, llm)
    ready, resume = Event(), Event()
    retrieve = DocumentRetriever.retrieve

    def paused(self: DocumentRetriever, **kwargs: Any) -> Any:
        result = retrieve(self, **kwargs)
        assert result.chunks
        ready.set()
        assert resume.wait(15)
        return result

    def unavailable(*args: Any) -> None:
        raise RuntimeError("private repository failure")

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as worker:
        workspace_id, conversation_id = _prepared(client)
        repository = app.state.repository
        monkeypatch.setattr(DocumentRetriever, "retrieve", paused)
        future = worker.submit(_ask, client, conversation_id)
        try:
            assert ready.wait(15), "retrieval did not pause with evidence"
            if change == "withdraw":
                assert (
                    client.delete(f"/api/v1/workspaces/{workspace_id}/consent").status_code == 200
                )
            elif change == "delete":
                assert client.delete(f"/api/v1/workspaces/{workspace_id}").status_code == 204
            elif change == "collection":
                collection_id = repository.get_conversation(
                    conversation_id, LOCAL_DEV_TENANT_ID
                ).document_collection_id
                assert (
                    client.delete(f"/api/v1/document-collections/{collection_id}").status_code
                    == 204
                )
            elif change == "expire":
                workspace = repository._workspaces[workspace_id]
                repository._workspaces[workspace_id] = replace(
                    workspace, expires_at=workspace.expires_at - timedelta(days=365)
                )
            else:
                monkeypatch.setattr(repository, "workspace_for_dispatch", unavailable)
        finally:
            resume.set()
        response = future.result(timeout=15)
        assert not llm.evidence_sent()
        assert response.status_code == 422, response.text
        assert "private repository failure" not in response.text
        assert all(text not in response.text for text in INDEXED_TEXT)


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "encrypted"])
def test_generation_change_before_dispatch_with_collection_still_bound(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = Deployment("dispatch_reset", key)
    llm = RecordingLLM()
    retrieve = DocumentRetriever.retrieve

    def reset_after_retrieval(self: DocumentRetriever, **kwargs: Any) -> Any:
        result = retrieve(self, **kwargs)
        assert result.chunks
        self.clear()
        return result

    with TestClient(_app(deployment, llm)) as client:
        _, conversation_id = _prepared(client)
        monkeypatch.setattr(DocumentRetriever, "retrieve", reset_after_retrieval)
        response = _ask(client, conversation_id)
        assert response.status_code == 422
        assert response.json()["error"]["message"] == "Model dispatch is not authorized."
        assert not llm.evidence_sent()
