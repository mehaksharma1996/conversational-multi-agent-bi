"""SEC-2 S2: the API, MCP and Streamlit callers of the shared document-index selector.

Contract section 12 (SEC-2 S2): each caller reaches the index only through the selector, the API
lifecycle retires an index before removing it, MCP opens it read-only and bound to its tenant, and
telemetry carries only allowlisted, content-free state. Offline and deterministic; keys synthetic.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import src.documents.sqlite_index as sqlite_index
from apps.api.main import create_app
from apps.mcp import server as mcp_server
from apps.mcp.config import McpConfigurationError, load_mcp_config
from config.settings import Settings
from packages.governance import InMemoryAuditSink
from packages.observability import InMemoryTelemetrySink
from src.documents.index_selection import SQLITE_FILENAME, open_document_index
from src.documents.index_types import DocumentIndexError
from src.storage.sqlite_store import SQLiteStore
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.document_index_support import LookupEmbedder, chunks_for
from tests.test_api_features import FakeEmbedder, FakeLLM, _pdf_payload
from tests.test_api_features import _settings as _feature_settings
from tests.test_utils import isolated_directory_path

KEY = bytes.fromhex("6b" * 32)
WORKSPACE = "ws_" + "0" * 32
QUESTION = "According to the policy, what needs escalation?"
# Strings that must never reach telemetry or audit: document text, filenames, the key.
CANARIES = ("escalation", "Transactions over 50", "policy.pdf", KEY.hex(), "6b6b6b6b")


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no process-wide cache, so counters belong to it alone."""
    monkeypatch.setattr(sqlite_index, "_CACHE", None)


def _sqlite_settings(root: Path, key: bytes | None, **overrides: Any) -> Settings:
    return replace(
        _feature_settings(root),
        document_index_backend="sqlite",
        document_index_dir=root / "docindex",
        sqlite_encryption_key=key,
        **overrides,
    )


class Deployment:
    def __init__(self, name: str, key: bytes | None, **overrides: Any) -> None:
        self.root = isolated_directory_path(name)
        self.settings = _sqlite_settings(self.root, key, **overrides)
        self.telemetry = InMemoryTelemetrySink()
        self.audit = InMemoryAuditSink()

    def app(self) -> FastAPI:
        self.telemetry = InMemoryTelemetrySink()
        return create_app(
            settings=self.settings,
            embedder_factory=lambda _model: FakeEmbedder(),
            llm_client_factory=lambda _settings: FakeLLM(),
            telemetry_sink=self.telemetry,
            audit_sink=self.audit,
        )

    def recorded_text(self) -> str:
        events = [repr(dict(event.attributes)) for event in self.telemetry.events]
        audits = [repr(event) for event in self.audit.events]
        return "\n".join(events + audits)


def _upload_documents(client: TestClient, workspace_id: str) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/workspaces/{workspace_id}/document-collections",
        files=[("files", ("policy.pdf", _pdf_payload(), "application/pdf"))],
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _ask(client: TestClient, workspace_id: str, collection_id: str) -> dict[str, Any]:
    assert (
        client.put(
            f"/api/v1/workspaces/{workspace_id}/consent",
            json={"accepted": True, "notice_version": "2026-09"},
        ).status_code
        == 200
    )
    conversation = client.post(
        f"/api/v1/workspaces/{workspace_id}/conversations",
        json={"document_collection_id": collection_id},
    )
    assert conversation.status_code == 201, conversation.text
    message = client.post(
        f"/api/v1/conversations/{conversation.json()['id']}/messages",
        json={"question": QUESTION},
    )
    assert message.status_code == 201, message.text
    body: dict[str, Any] = message.json()
    return body


# --- API: ingestion, retrieval, lifecycle, telemetry ----------------------------------------------


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_api_indexes_into_docindex_answers_and_retires_on_delete(key: bytes | None) -> None:
    deployment = Deployment(f"s2_api_{'keyed' if key else 'plain'}", key, metrics_enabled=True)
    app = deployment.app()
    with TestClient(app) as client:
        started = dict(deployment.telemetry.named("service.started")[-1].attributes)
        assert started["document_index_backend"] == "sqlite"
        assert started["document_index_encrypted"] is (key is not None)
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        workspace_dir = app.state.repository.workspace_dir(workspace_id, LOCAL_DEV_TENANT_ID)
        collection = _upload_documents(client, workspace_id)

        index_file = workspace_dir / "docindex" / SQLITE_FILENAME
        assert index_file.is_file()
        assert not (workspace_dir / "vectorstore").exists()
        header = index_file.read_bytes()[:16]
        assert (header == b"SQLite format 3\x00") is (key is None)

        answer = _ask(client, workspace_id, collection["id"])
        assert answer["route"] == "rag"
        assert answer["sources"]

        cache = sqlite_index.get_vector_cache()
        assert cache.stats()["entries"] >= 1
        # Process-wide cache state is a service-level metric with fixed labels only.
        scraped = client.get("/metrics").text
        assert 'bi_document_index_cache_operations{operation="misses"}' in scraped
        assert 'bi_document_index_cache_bytes{state="ceiling"}' in scraped
        assert "bi_document_index_cache_entries" in scraped
        assert "peak" not in scraped
        for canary in CANARIES:
            assert canary not in scraped
        assert workspace_id not in scraped and str(deployment.root) not in scraped

        deleted = client.delete(f"/api/v1/workspaces/{workspace_id}")
        assert deleted.status_code == 204
        assert not workspace_dir.exists()
        stats = cache.stats()
        assert stats["entries"] == 0
        assert stats["invalidations"]["retire"] >= 1

    recorded = deployment.recorded_text()
    for canary in CANARIES:
        assert canary not in recorded
    assert str(deployment.root) not in recorded
    # Request spans carry the backend token only: the process-wide, cross-tenant cache counters
    # never ride on a tenant's request (they are scraped from /metrics instead).
    operations = [e for e in deployment.telemetry.events if e.name != "service.started"]
    assert any(e.attributes.get("document_index_backend") == "sqlite" for e in operations)
    attribute_names = {name for e in deployment.telemetry.events for name in e.attributes}
    assert not any(name.startswith("index_cache_") for name in attribute_names)


def test_api_sqlite_index_survives_a_restart_with_durable_metadata() -> None:
    deployment = Deployment("s2_api_restart", KEY, durable_metadata=True)
    with TestClient(deployment.app()) as client:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        collection = _upload_documents(client, workspace_id)

    with TestClient(deployment.app()) as client:
        restored = client.get(f"/api/v1/document-collections/{collection['id']}")
        assert restored.status_code == 200
        answer = _ask(client, workspace_id, collection["id"])
        assert answer["route"] == "rag"
        assert answer["sources"]


def test_api_refuses_a_wrong_key_for_an_existing_index_without_disclosure() -> None:
    deployment = Deployment("s2_api_wrong_key", KEY, durable_metadata=True)
    with TestClient(deployment.app()) as client:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
        collection = _upload_documents(client, workspace_id)
    index_files = sorted(deployment.root.rglob(f"docindex/{SQLITE_FILENAME}"))
    assert len(index_files) == 1
    before = hashlib.sha256(index_files[0].read_bytes()).hexdigest()

    other = bytes.fromhex("7c" * 32)
    deployment.settings = replace(deployment.settings, sqlite_encryption_key=other)
    with TestClient(deployment.app()) as client:
        restored = client.get(f"/api/v1/document-collections/{collection['id']}")
        # The collection cannot be recovered with the wrong key. Since SEC-2 S4 its record is kept
        # and marked unavailable, never silently dropped, and the index is still never served.
        assert restored.status_code == 200
        assert restored.json()["status"] == "unavailable"
        repository = client.app.state.repository
        record = repository.get_document_collection(collection["id"], LOCAL_DEV_TENANT_ID)
        assert record.retriever is None and record.failure == "index_key_mismatch"
    assert hashlib.sha256(index_files[0].read_bytes()).hexdigest() == before
    recorded = deployment.recorded_text()
    assert KEY.hex() not in recorded and other.hex() not in recorded


# --- MCP: configuration, read-only, tenant binding ------------------------------------------------


def _mcp_root(name: str, key: bytes | None = None) -> tuple[Path, Path]:
    root = isolated_directory_path(name)
    database = root / "data.db"
    SQLiteStore(database, encryption_key=key).save_dataframe(pd.DataFrame({"amount": [1.0, 2.0]}))
    return root, database


def _write_index(directory: Path, scope: str, key: bytes | None, settings: Settings) -> Path:
    embedder = LookupEmbedder()
    store = open_document_index(
        "sqlite",
        directory=directory,
        embedder=embedder,
        embedding_model=settings.embedding_model,
        scope=scope,
        encryption_key=key,
    )
    store.replace_chunks(chunks_for([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], embedder))
    store.close()
    return directory / SQLITE_FILENAME


def test_mcp_sqlite_configuration_fails_closed_on_ambiguous_or_missing_inputs() -> None:
    root, database = _mcp_root("s2_mcp_config")
    settings = _sqlite_settings(root, None)
    index = _write_index(root / "docindex", f"{LOCAL_DEV_TENANT_ID}/{WORKSPACE}", None, settings)
    base = {"MCP_DATABASE_PATH": str(database)}
    cases = [
        {"MCP_VECTORSTORE_DIR": str(root)},
        {"MCP_COLLECTION_NAME": "uploaded_documents"},
        {
            "MCP_DOCUMENT_INDEX_PATH": str(root / "missing.sqlite3"),
            "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE,
        },
        {"MCP_DOCUMENT_INDEX_PATH": str(index), "MCP_DOCUMENT_INDEX_WORKSPACE": "../ws_x"},
        {"MCP_DOCUMENT_INDEX_PATH": str(index)},
        {"MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE},
    ]
    for case in cases:
        with pytest.raises(McpConfigurationError):
            load_mcp_config({**base, **case}, settings)

    # SEC-2 S5: the retired Chroma variables fail closed and name their replacement.
    with pytest.raises(McpConfigurationError, match="MCP_DOCUMENT_INDEX_PATH"):
        load_mcp_config({**base, "MCP_VECTORSTORE_DIR": str(root)}, settings)
    pgvector = replace(settings, document_index_backend="pgvector")
    with pytest.raises(McpConfigurationError, match="DOCUMENT_INDEX_BACKEND=sqlite"):
        load_mcp_config({**base, "MCP_DOCUMENT_INDEX_PATH": str(index)}, pgvector)

    config = load_mcp_config(
        {**base, "MCP_DOCUMENT_INDEX_PATH": str(index), "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE},
        settings,
    )
    assert not hasattr(config, "vectorstore_dir")
    assert config.document_index_scope == f"{config.tenant_id}/{WORKSPACE}"


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_mcp_opens_the_index_read_only_and_never_writes(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, database = _mcp_root(f"s2_mcp_ro_{'keyed' if key else 'plain'}", key)
    settings = _sqlite_settings(root, key)
    index = _write_index(root / "docindex", f"{LOCAL_DEV_TENANT_ID}/{WORKSPACE}", key, settings)
    before = hashlib.sha256(index.read_bytes()).hexdigest()
    query = LookupEmbedder({"where": [1.0, 0.0, 0.0]})
    monkeypatch.setattr(mcp_server, "SentenceTransformerEmbedder", lambda _model: query)
    monkeypatch.setattr(mcp_server, "JsonlAuditSink", lambda _dir: InMemoryAuditSink())
    config = load_mcp_config(
        {
            "MCP_DATABASE_PATH": str(database),
            "MCP_DOCUMENT_INDEX_PATH": str(index),
            "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE,
        },
        settings,
    )

    core = mcp_server.build_core_from_config(config)
    assert core.documents_enabled
    result = core.search_documents("where", top_k=2)
    assert len(result.passages) == 2

    store = core._retriever.store  # type: ignore[union-attr]
    for write in (store.reset, store.retire, lambda: store.replace_chunks([])):
        with pytest.raises(PermissionError):
            write()
    store.close()
    assert hashlib.sha256(index.read_bytes()).hexdigest() == before


def test_mcp_refuses_another_tenants_index(monkeypatch: pytest.MonkeyPatch) -> None:
    root, database = _mcp_root("s2_mcp_tenant")
    settings = _sqlite_settings(root, None)
    index = _write_index(root / "docindex", f"{'b' * 32}/{WORKSPACE}", None, settings)
    monkeypatch.setattr(mcp_server, "SentenceTransformerEmbedder", lambda _model: LookupEmbedder())
    monkeypatch.setattr(mcp_server, "JsonlAuditSink", lambda _dir: InMemoryAuditSink())
    config = load_mcp_config(
        {
            "MCP_DATABASE_PATH": str(database),
            "MCP_DOCUMENT_INDEX_PATH": str(index),
            "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE,
        },
        settings,
    )
    with pytest.raises(DocumentIndexError) as raised:
        mcp_server.build_core_from_config(config)
    assert raised.value.category == "index_scope_mismatch"


def test_mcp_without_a_key_cannot_open_a_keyed_index(monkeypatch: pytest.MonkeyPatch) -> None:
    root, database = _mcp_root("s2_mcp_unkeyed")
    keyed = _sqlite_settings(root, KEY)
    index = _write_index(root / "docindex", f"{LOCAL_DEV_TENANT_ID}/{WORKSPACE}", KEY, keyed)
    monkeypatch.setattr(mcp_server, "SentenceTransformerEmbedder", lambda _model: LookupEmbedder())
    monkeypatch.setattr(mcp_server, "JsonlAuditSink", lambda _dir: InMemoryAuditSink())
    config = load_mcp_config(
        {
            "MCP_DATABASE_PATH": str(database),
            "MCP_DOCUMENT_INDEX_PATH": str(index),
            "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE,
        },
        _sqlite_settings(root, None),
    )
    with pytest.raises(DocumentIndexError) as raised:
        mcp_server.build_core_from_config(config)
    assert raised.value.category == "index_key_mismatch"


# --- Streamlit (developer environment only) -------------------------------------------------------


def test_streamlit_opens_the_selected_backend_with_a_session_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("streamlit")
    from src.ui import upload_panel

    root = isolated_directory_path("s2_streamlit")
    monkeypatch.setattr(upload_panel, "_get_embedder", lambda _model: LookupEmbedder())
    session = _sqlite_settings(root, KEY).for_session(LOCAL_DEV_TENANT_ID, "c" * 32)
    store = upload_panel._open_document_store(session)
    assert isinstance(store, sqlite_index.SqliteDocumentStore)
    store.close()
    assert session.session_dir is not None
    assert (session.session_dir / "docindex" / SQLITE_FILENAME).is_file()
    assert not (root / "vectorstore").exists()

    with pytest.raises(ValueError):
        upload_panel._open_document_store(replace(session, document_index_backend="pgvector"))
