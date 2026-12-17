"""#262: a resumed SQL approval never re-sends document criteria a re-upload is superseding.

The criteria were retrieved by the earlier question request and live in the approval checkpoint,
so the approval's own retriever has no generation to compare. The workspace's document-change
version closes the window between the new index write and the collection record swap. Ported,
narrowed to the supported backends, from the #262 adversarial work-in-progress
(``sprint/g-consent``); offline and deterministic, keys synthetic.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.documents.sqlite_index as sqlite_index
from packages.retrieval import DocumentApplicationService
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.test_document_index_callers import KEY, Deployment, _upload_documents
from tests.test_document_index_revocation import RecordingLLM, _app

CRITERIA_PROMPT = "structured document criteria"


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_index, "_CACHE", None)


def _fail_first_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """The approved SQL fails once, so the resume makes a correction call with the criteria."""
    import src.orchestration.langgraph_orchestrator as orchestrator

    execute = orchestrator.execute_sql
    failed: list[bool] = []

    def flaky(*args: Any) -> Any:
        if not failed:
            failed.append(True)
            raise RuntimeError("no such column: transient")
        return execute(*args)

    monkeypatch.setattr(orchestrator, "execute_sql", flaky)


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "encrypted"])
@pytest.mark.parametrize("change", ["none", "upload_in_progress", "collection_deleted"])
def test_resumed_approval_never_resends_superseded_criteria(
    key: bytes | None, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_api_features import _prepare_hybrid_context

    deployment = Deployment(f"resume_{change}_{'k' if key else 'p'}", key)
    llm = RecordingLLM()
    app = _app(deployment, llm)
    indexed, resume_upload = Event(), Event()
    index = DocumentApplicationService.index

    def held(self: DocumentApplicationService, command: Any) -> Any:
        result = index(self, command)
        indexed.set()
        assert resume_upload.wait(30)
        return result

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as worker:
        workspace_id, conversation_id = _prepare_hybrid_context(client)
        pending = client.post(
            f"/api/v1/conversations/{conversation_id}/messages",
            json={
                "question": "Which uploaded transactions violate the policy?",
                "require_sql_approval": True,
            },
        ).json()
        assert pending["status"] == "pending_approval", pending
        assert any(CRITERIA_PROMPT in prompt for prompt in llm.prompts)
        before = len(llm.prompts)
        _fail_first_execution(monkeypatch)
        upload = None
        try:
            if change == "upload_in_progress":  # held after its index write, before the swap
                monkeypatch.setattr(DocumentApplicationService, "index", held)
                upload = worker.submit(_upload_documents, client, workspace_id)
                assert indexed.wait(30), "the upload did not write its index"
            elif change == "collection_deleted":
                collection = app.state.repository.get_conversation(
                    conversation_id, LOCAL_DEV_TENANT_ID
                ).document_collection_id
                assert client.delete(f"/api/v1/document-collections/{collection}").is_success
            decided = client.post(
                f"/api/v1/messages/{pending['id']}/approval", json={"decision": "approve"}
            )
        finally:
            resume_upload.set()
        if upload is not None:
            upload.result(timeout=30)
        after = llm.prompts[before:]
        if change == "none":
            assert decided.status_code == 200, decided.text
            assert any(CRITERIA_PROMPT in prompt for prompt in after), "control made no call"
        else:
            assert decided.status_code in {404, 422}, decided.text
            assert not after, "a resumed approval dispatched superseded document criteria"
