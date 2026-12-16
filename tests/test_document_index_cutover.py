"""SEC-2 S4: the sqlite cutover and existing Chroma workspaces (contract section 11).

A legacy collection is created the way a real deployment created one: the API runs with the
Chroma backend (still installed until S5) and indexes a PDF. The restart then runs on the new
default.

The tests also cover a sqlite index that fails closed after a restart: a wrong key, a missing
file, or a corrupt file. Such a collection is kept as ``unavailable`` and is never presented as
a re-upload. Every test uses synthetic data only.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.documents.index_selection as index_selection
import src.documents.sqlite_index as sqlite_index
from apps.api.main import create_app
from config.settings import Settings
from packages.governance import InMemoryAuditSink
from packages.observability import InMemoryTelemetrySink
from src.documents.index_selection import SQLITE_FILENAME
from src.documents.index_types import LEGACY_INDEX_MESSAGE
from src.llm.base import LLMResponse
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.test_api_features import FakeEmbedder, FakeLLM, _pdf_payload
from tests.test_api_features import _settings as _feature_settings
from tests.test_utils import isolated_directory_path

KEY = bytes.fromhex("5d" * 32)
QUESTION = "According to the policy, what needs escalation?"
# Strings that must never appear in a refusal, telemetry or audit.
CANARIES = ("escalation", "Transactions over 50", "policy.pdf", "vectorstore", "docindex", "chroma")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_index, "_CACHE", None)


class CountingLLM(FakeLLM):
    def __init__(self) -> None:
        self.calls = 0

    def generate(self, prompt: str) -> LLMResponse:
        self.calls += 1
        return super().generate(prompt)


class CountingEmbedder(FakeEmbedder):
    def __init__(self) -> None:
        self.calls = 0

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return super().embed_texts(texts)


class Deployment:
    """One durable deployment whose settings can change between restarts."""

    def __init__(self, name: str, backend: str, key: bytes | None = None) -> None:
        self.root = isolated_directory_path(name)
        self.settings: Settings = replace(
            _feature_settings(self.root),
            document_index_backend=backend,
            document_index_dir=self.root / "docindex",
            sqlite_encryption_key=key,
            durable_metadata=True,
        )
        self.llm = CountingLLM()
        self.embedder = CountingEmbedder()
        self.telemetry = InMemoryTelemetrySink()
        self.audit = InMemoryAuditSink()

    def app(self, **changes: Any) -> FastAPI:
        if changes:
            self.settings = replace(self.settings, **changes)
        self.llm = CountingLLM()
        self.embedder = CountingEmbedder()
        return create_app(
            settings=self.settings,
            embedder_factory=lambda _model: self.embedder,
            llm_client_factory=lambda _settings: self.llm,
            telemetry_sink=self.telemetry,
            audit_sink=self.audit,
        )

    def recorded_text(self) -> str:
        events = [repr(dict(event.attributes)) for event in self.telemetry.events]
        return "\n".join(events + [repr(event) for event in self.audit.events])


def _upload(client: TestClient, workspace_id: str, payload: bytes | None = None) -> Any:
    return client.post(
        f"/api/v1/workspaces/{workspace_id}/document-collections",
        files=[("files", ("policy.pdf", payload or _pdf_payload(), "application/pdf"))],
    )


def _consent(client: TestClient, workspace_id: str) -> None:
    accepted = client.put(
        f"/api/v1/workspaces/{workspace_id}/consent",
        json={"accepted": True, "notice_version": "2026-09"},
    )
    assert accepted.status_code == 200, accepted.text


def _conversation(client: TestClient, workspace_id: str, collection_id: str) -> str:
    created = client.post(
        f"/api/v1/workspaces/{workspace_id}/conversations",
        json={"document_collection_id": collection_id},
    )
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


def _ask(client: TestClient, conversation_id: str) -> Any:
    return client.post(
        f"/api/v1/conversations/{conversation_id}/messages", json={"question": QUESTION}
    )


def _tree_digest(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _legacy_workspace(deployment: Deployment) -> tuple[str, str, str, Path]:
    """Index a PDF on the Chroma backend, ask once, and stop: a pre-S4 workspace on disk."""
    app = deployment.app()
    with TestClient(app) as client:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        _consent(client, workspace_id)
        uploaded = _upload(client, workspace_id)
        assert uploaded.status_code == 201, uploaded.text
        collection_id = uploaded.json()["id"]
        conversation_id = _conversation(client, workspace_id, collection_id)
        answered = _ask(client, conversation_id)
        assert answered.status_code == 201, answered.text
        workspace_dir = app.state.repository.workspace_dir(workspace_id, LOCAL_DEV_TENANT_ID)
    legacy = workspace_dir / "vectorstore"
    assert (legacy / "chroma.sqlite3").is_file()
    assert not (workspace_dir / "docindex").exists()
    return workspace_id, collection_id, conversation_id, workspace_dir


class ChromaGuard:
    """Once armed, records and refuses any construction of the Chroma store."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.opened: list[str] = []

    def arm(self) -> None:
        opened = self.opened

        class Refused:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                opened.append("chroma")
                raise AssertionError("A legacy Chroma index was opened")

        self._monkeypatch.setattr(index_selection, "ChromaDocumentStore", Refused)


@pytest.fixture
def chroma_never_opened(monkeypatch: pytest.MonkeyPatch) -> ChromaGuard:
    return ChromaGuard(monkeypatch)


def _assert_legacy_refusal(response: Any) -> None:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "legacy_index_requires_reupload"
    assert error["message"] == LEGACY_INDEX_MESSAGE
    for canary in CANARIES:
        assert canary not in response.text.lower() or canary in LEGACY_INDEX_MESSAGE.lower()


# --- legacy (Chroma-built) collections ------------------------------------------------------------


def test_a_legacy_collection_is_kept_marked_and_refused_without_a_model_or_its_files(
    chroma_never_opened: ChromaGuard,
) -> None:
    deployment = Deployment("s4_legacy_restart", "chroma")
    workspace_id, collection_id, conversation_id, workspace_dir = _legacy_workspace(deployment)
    legacy_before = _tree_digest(workspace_dir / "vectorstore")
    chroma_never_opened.arm()  # only after the legacy workspace exists

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        collection = client.get(f"/api/v1/document-collections/{collection_id}")
        assert collection.status_code == 200, collection.text
        body = collection.json()
        assert body["status"] == "requires_reupload"
        assert body["filenames"] == ["policy.pdf"] and body["chunk_count"] >= 1

        # Conversation history survives: the conversation and its answered message.
        history = client.get(f"/api/v1/conversations/{conversation_id}/messages")
        assert history.status_code == 200, history.text
        assert len(history.json()["messages"]) == 1

        _assert_legacy_refusal(_ask(client, conversation_id))
        fresh = _conversation(client, workspace_id, collection_id)
        _assert_legacy_refusal(_ask(client, fresh))
        assert deployment.llm.calls == 0, "no model call for a legacy collection"
        assert deployment.embedder.calls == 0, "no retrieval for a legacy collection"

    assert chroma_never_opened.opened == []
    assert _tree_digest(workspace_dir / "vectorstore") == legacy_before, "never read or changed"
    assert not (workspace_dir / "docindex").exists(), "no sqlite index is created for it"
    # Never reported as migrated: no event or attribute says so (the metadata store's own schema
    # migration counter, metadata_migrations_applied, is unrelated and allowed).
    recorded = deployment.recorded_text().replace("metadata_migrations_applied", "")
    assert "migrat" not in recorded.lower()


def test_a_legacy_row_whose_directory_is_gone_is_still_legacy(
    chroma_never_opened: ChromaGuard,
) -> None:
    deployment = Deployment("s4_legacy_no_dir", "chroma")
    _, collection_id, conversation_id, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()
    for path in sorted((workspace_dir / "vectorstore").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    (workspace_dir / "vectorstore").rmdir()

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        assert client.get(f"/api/v1/document-collections/{collection_id}").json()["status"] == (
            "requires_reupload"
        )
        _assert_legacy_refusal(_ask(client, conversation_id))
    assert deployment.llm.calls == 0 and chroma_never_opened.opened == []


def test_a_legacy_directory_without_a_row_is_never_opened(chroma_never_opened: ChromaGuard) -> None:
    chroma_never_opened.arm()
    deployment = Deployment("s4_legacy_orphan", "sqlite")
    app = deployment.app()
    with TestClient(app) as client:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        workspace_dir = app.state.repository.workspace_dir(workspace_id, LOCAL_DEV_TENANT_ID)
    orphan = workspace_dir / "vectorstore" / "chroma.sqlite3"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"legacy bytes that are not a database")

    with TestClient(deployment.app()) as client:
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200
    assert orphan.read_bytes() == b"legacy bytes that are not a database"
    assert chroma_never_opened.opened == []


def test_a_missing_sqlite_index_beside_a_chroma_directory_is_legacy(
    chroma_never_opened: ChromaGuard,
) -> None:
    # Contract section 11, second detection rule: a vectorstore/ holding chroma.sqlite3 and no
    # docindex/ index makes the collection legacy even when its row names sqlite.
    chroma_never_opened.arm()
    deployment = Deployment("s4_legacy_by_directory", "sqlite")
    _, collection_id, conversation_id, index_file = _sqlite_workspace(deployment)
    index_file.unlink()
    legacy = index_file.parent.parent / "vectorstore" / "chroma.sqlite3"
    legacy.parent.mkdir()
    legacy.write_bytes(b"legacy bytes that are not a database")

    with TestClient(deployment.app()) as client:
        body = client.get(f"/api/v1/document-collections/{collection_id}").json()
        assert body["status"] == "requires_reupload"
        _assert_legacy_refusal(_ask(client, conversation_id))
    assert deployment.llm.calls == 0 and deployment.embedder.calls == 0
    assert legacy.read_bytes() == b"legacy bytes that are not a database"
    assert not index_file.exists(), "no sqlite index is created for it"
    assert chroma_never_opened.opened == []


def test_repeated_restarts_keep_the_legacy_collection(chroma_never_opened: ChromaGuard) -> None:
    deployment = Deployment("s4_legacy_repeat", "chroma")
    _, collection_id, conversation_id, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()
    before = _tree_digest(workspace_dir / "vectorstore")
    for _ in range(3):
        with TestClient(deployment.app(document_index_backend="sqlite")) as client:
            restored = client.get(f"/api/v1/document-collections/{collection_id}")
            assert restored.json()["status"] == "requires_reupload"
            assert client.get(f"/api/v1/conversations/{conversation_id}").status_code == 200
    assert _tree_digest(workspace_dir / "vectorstore") == before
    assert chroma_never_opened.opened == []


def test_a_successful_reupload_makes_the_workspace_ready_and_removes_the_legacy_directory(
    chroma_never_opened: ChromaGuard,
) -> None:
    deployment = Deployment("s4_legacy_reupload", "chroma")
    workspace_id, collection_id, _, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        uploaded = _upload(client, workspace_id)
        assert uploaded.status_code == 201, uploaded.text
        assert uploaded.json()["status"] == "ready"
        new_id = uploaded.json()["id"]
        assert new_id != collection_id
        assert client.get(f"/api/v1/document-collections/{collection_id}").status_code == 404
        assert not (workspace_dir / "vectorstore").exists(), "removed after the new commit"
        assert (workspace_dir / "docindex" / SQLITE_FILENAME).is_file()
        answered = _ask(client, _conversation(client, workspace_id, new_id))
        assert answered.status_code == 201, answered.text
        assert answered.json()["route"] == "rag" and answered.json()["sources"]

    with TestClient(deployment.app()) as client:  # and it stays ready after a restart
        assert client.get(f"/api/v1/document-collections/{new_id}").json()["status"] == "ready"
    assert chroma_never_opened.opened == []


def test_a_failed_reupload_keeps_the_legacy_collection_and_its_directory(
    chroma_never_opened: ChromaGuard,
) -> None:
    deployment = Deployment("s4_legacy_failed_upload", "chroma")
    workspace_id, collection_id, _, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()
    before = _tree_digest(workspace_dir / "vectorstore")

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        failed = _upload(client, workspace_id, payload=b"%PDF-1.4 not really a pdf")
        assert failed.status_code == 422, failed.text
        kept = client.get(f"/api/v1/document-collections/{collection_id}")
        assert kept.status_code == 200 and kept.json()["status"] == "requires_reupload"
    assert _tree_digest(workspace_dir / "vectorstore") == before
    assert chroma_never_opened.opened == []


def test_deleting_a_legacy_collection_removes_it_without_opening_it(
    chroma_never_opened: ChromaGuard,
) -> None:
    deployment = Deployment("s4_legacy_delete", "chroma")
    workspace_id, collection_id, _, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        assert client.delete(f"/api/v1/document-collections/{collection_id}").status_code == 204
        assert not (workspace_dir / "vectorstore").exists()
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200
    with TestClient(deployment.app()) as client:
        assert client.get(f"/api/v1/document-collections/{collection_id}").status_code == 404
    assert chroma_never_opened.opened == []


@pytest.mark.parametrize("how", ["delete", "expire"])
def test_workspace_deletion_and_expiry_remove_a_legacy_workspace(
    how: str, chroma_never_opened: ChromaGuard
) -> None:
    deployment = Deployment(f"s4_legacy_{how}", "chroma")
    workspace_id, collection_id, _, workspace_dir = _legacy_workspace(deployment)
    chroma_never_opened.arm()

    with TestClient(deployment.app(document_index_backend="sqlite")) as client:
        repository = client.app.state.repository
        if how == "delete":
            assert client.delete(f"/api/v1/workspaces/{workspace_id}").status_code == 204
        else:
            workspace = repository._workspaces[workspace_id]
            repository._workspaces[workspace_id] = type(workspace)(
                **{**workspace.__dict__, "expires_at": datetime.now(UTC) - timedelta(minutes=1)}
            )
            assert repository.purge_expired() == 1
        assert client.get(f"/api/v1/document-collections/{collection_id}").status_code == 404
    assert not workspace_dir.exists()
    assert chroma_never_opened.opened == []


def test_the_rollback_backend_still_opens_a_chroma_collection() -> None:
    """Contract section 11: before S5, DOCUMENT_INDEX_BACKEND=chroma is the emergency rollback."""
    deployment = Deployment("s4_rollback", "chroma")
    _, collection_id, conversation_id, _ = _legacy_workspace(deployment)
    with TestClient(deployment.app()) as client:
        assert client.get(f"/api/v1/document-collections/{collection_id}").json()["status"] == (
            "ready"
        )
        answered = _ask(client, conversation_id)
        assert answered.status_code == 201, answered.text


# --- sqlite indexes that fail closed after a restart ----------------------------------------------


def _sqlite_workspace(deployment: Deployment) -> tuple[str, str, str, Path]:
    app = deployment.app()
    with TestClient(app) as client:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        _consent(client, workspace_id)
        uploaded = _upload(client, workspace_id)
        assert uploaded.status_code == 201, uploaded.text
        collection_id = uploaded.json()["id"]
        conversation_id = _conversation(client, workspace_id, collection_id)
        workspace_dir = app.state.repository.workspace_dir(workspace_id, LOCAL_DEV_TENANT_ID)
    index_file = workspace_dir / "docindex" / SQLITE_FILENAME
    assert index_file.is_file()
    return workspace_id, collection_id, conversation_id, index_file


def _break(index_file: Path, deployment: Deployment, failure: str) -> dict[str, Any]:
    if failure == "wrong_key":
        return {"sqlite_encryption_key": bytes.fromhex("7c" * 32)}
    if failure == "missing":
        index_file.unlink()
        return {}
    data = bytearray(index_file.read_bytes())
    data[4096:4160] = bytes(64)  # corrupt a page past the header
    index_file.write_bytes(bytes(data))
    return {}


@pytest.mark.parametrize("failure", ["wrong_key", "missing", "corrupt"])
def test_a_sqlite_index_that_fails_closed_is_unavailable_not_a_reupload(failure: str) -> None:
    deployment = Deployment(f"s4_unavailable_{failure}", "sqlite", key=KEY)
    workspace_id, collection_id, _, index_file = _sqlite_workspace(deployment)
    changes = _break(index_file, deployment, failure)
    kept = index_file.read_bytes() if index_file.exists() else None

    with TestClient(deployment.app(**changes)) as client:
        collection = client.get(f"/api/v1/document-collections/{collection_id}")
        assert collection.status_code == 200, collection.text
        assert collection.json()["status"] == "unavailable"
        if failure != "wrong_key":
            # With a wrong key the encrypted content store is unreadable too (ADR 0021), so no
            # conversation can be created there; the index side is what this test pins.
            _consent(client, workspace_id)
            refused = _ask(client, _conversation(client, workspace_id, collection_id))
            assert refused.status_code == 409, refused.text
            assert refused.json()["error"]["code"] == "document_index_unavailable"
            assert "retired search backend" not in refused.text
            for canary in CANARIES:
                assert canary not in refused.text.lower()
        assert deployment.llm.calls == 0 and deployment.embedder.calls == 0
        # The file is kept for inspection, unchanged; a missing one is not recreated.
        assert (index_file.read_bytes() if index_file.exists() else None) == kept

        # The recovery path: delete the documents, then upload them again.
        assert client.delete(f"/api/v1/document-collections/{collection_id}").status_code == 204
        assert not index_file.exists()
        uploaded = _upload(client, workspace_id)
        assert uploaded.status_code == 201, uploaded.text
        assert uploaded.json()["status"] == "ready"
    recorded = deployment.recorded_text()
    assert KEY.hex() not in recorded and str(deployment.root) not in recorded


def test_a_ready_sqlite_collection_delete_retires_then_removes_its_file() -> None:
    deployment = Deployment("s4_delete_ready", "sqlite", key=KEY)
    workspace_id, collection_id, _, index_file = _sqlite_workspace(deployment)
    with TestClient(deployment.app()) as client:
        assert client.delete(f"/api/v1/document-collections/{collection_id}").status_code == 204
        assert not index_file.exists()
        assert sqlite_index.get_vector_cache().stats()["invalidations"]["retire"] >= 1
        again = _upload(client, workspace_id)  # a retired file no longer blocks the path
        assert again.status_code == 201, again.text


# --- investigations -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("requires_reupload", "legacy_index_requires_reupload"),
        ("unavailable", "document_index_unavailable"),
    ],
)
def test_an_investigation_over_unusable_documents_is_refused_before_planning(
    status: str, code: str
) -> None:
    from apps.api.repository import DocumentCollectionRecord
    from tests.test_api_investigations import Deployment as InvestigationDeployment
    from tests.test_api_investigations import _create, _proposal

    deployment = InvestigationDeployment(f"s4_investigation_{status}")
    provider_calls: list[str] = []
    adapters = deployment.adapters
    planning, execution = adapters.planning, adapters.execution

    def counted_planning() -> Any:
        provider_calls.append("planning")
        return planning()

    def counted_execution() -> Any:
        provider_calls.append("execution")
        return execution()

    adapters.planning = counted_planning  # type: ignore[method-assign]
    adapters.execution = counted_execution  # type: ignore[method-assign]
    with TestClient(deployment.app()) as client:
        workspace_id, conversation_id, message_id = _proposal(client)
        repository = client.app.state.repository
        collection = DocumentCollectionRecord(
            id="docs_" + "e" * 32,
            workspace_id=workspace_id,
            tenant_id=LOCAL_DEV_TENANT_ID,
            filenames=("policy.pdf",),
            document_hashes=("0" * 64,),
            page_count=1,
            chunk_count=1,
            retriever=None,
            created_at=datetime.now(UTC),
            status=status,  # type: ignore[arg-type]
            index_backend="chroma" if status == "requires_reupload" else "sqlite",
            failure=(
                "legacy_index_requires_reupload"
                if status == "requires_reupload"
                else "index_unreadable"
            ),
        )
        repository._document_collections[collection.id] = collection
        conversation = repository._conversations[conversation_id]
        repository._conversations[conversation_id] = replace(
            conversation, document_collection_id=collection.id
        )
        provider_calls.clear()

        refused = _create(client, conversation_id, message_id)

        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == code
        assert len(client.app.state.investigation_records.records()) == 0
        assert provider_calls == [], "no planning or specialist provider was built"
