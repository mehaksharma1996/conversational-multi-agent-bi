"""Collection reset preserves a usable file. Session expiry revokes every live reader."""

from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

import src.documents.sqlite_index as sqlite_index
from src.documents.index_selection import SQLITE_FILENAME
from src.documents.index_types import DocumentIndexError
from src.documents.retriever import DocumentRetriever, RetrievalFilter, RetrievalResult
from src.storage.session_cleanup import (
    HEARTBEAT_FILENAME,
    cleanup_stale_sessions,
    renew_session_heartbeat,
    touch_session_heartbeat,
)
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.document_index_support import LookupEmbedder, chunks_for
from tests.test_api_features import FakeEmbedder
from tests.test_document_index_callers import (
    KEY,
    QUESTION,
    Deployment,
    _sqlite_settings,
    _upload_documents,
)


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlite_index, "_CACHE", None)


@pytest.mark.parametrize("key", [None, KEY], ids=["plain", "keyed"])
def test_collection_delete_invalidates_warm_reader_then_recreates(key: bytes | None) -> None:
    deployment = Deployment(f"reset_{bool(key)}", key)
    app = deployment.app()
    with TestClient(app) as client:
        workspace = client.post("/api/v1/workspaces").json()["id"]
        original = _upload_documents(client, workspace)
        root = app.state.repository.workspace_dir(workspace, LOCAL_DEV_TENANT_ID)
        store = sqlite_index.SqliteDocumentStore(
            root / "docindex" / SQLITE_FILENAME,
            FakeEmbedder(),
            scope=f"{LOCAL_DEV_TENANT_ID}/{workspace}",
            embedding_model=deployment.settings.embedding_model,
            encryption_key=key,
            read_only=True,
        )
        try:
            reader = DocumentRetriever(store)
            assert store.current_generation() >= 1  # warm: opened and readable
            assert "escalation" in reader.retrieve(QUESTION).chunks[0].text
            cache = sqlite_index.get_vector_cache()
            assert cache.stats()["entries"] == 1
            assert app.state.embedding_cache.entry_count > 0
            url = f"/api/v1/document-collections/{original['id']}"
            assert client.delete(url).status_code == 204
            assert client.delete(url).status_code == 404
            assert cache.stats()["entries"] == 0
            invalidations = cache.stats()["invalidations"]
            assert (invalidations["retire"], invalidations["reset"]) == (1, 0), invalidations
            assert app.state.embedding_cache.entry_count == 0
            # SEC-2 S4 retire-and-remove: the warm reader is retired, never reset in place, so
            # it fails closed instead of reading an empty (or later a different) collection.
            for probe in (store.current_generation, store.count, lambda: reader.retrieve(QUESTION)):
                with pytest.raises(DocumentIndexError, match="index_retired"):
                    probe()

            buffer = BytesIO()
            pdf = canvas.Canvas(buffer)
            pdf.drawString(72, 720, "Replacement policy for new customers.")
            pdf.save()
            created = client.post(
                f"/api/v1/workspaces/{workspace}/document-collections",
                files=[("files", ("new.pdf", buffer.getvalue(), "application/pdf"))],
            )
            # The retired reader never follows into a later collection at the same path.
            with pytest.raises(DocumentIndexError, match="index_retired"):
                reader.retrieve(QUESTION)
            if sys.platform == "win32":
                # The open warm handle made the delete defer removing the retired file (S4
                # ``_remove_index_directory``); the leftover fails closed until workspace deletion
                # (below) or expiry removes it. A known availability limit on Windows only; it
                # never serves retired data.
                assert created.status_code == 422, created.text
                assert created.json()["error"]["code"] == "document_index_unavailable"
                assert "escalation" not in created.text
            else:
                assert created.status_code == 201, created.text
                assert created.json()["id"] != original["id"]
                fresh = sqlite_index.SqliteDocumentStore(
                    root / "docindex" / SQLITE_FILENAME,
                    FakeEmbedder(),
                    scope=f"{LOCAL_DEV_TENANT_ID}/{workspace}",
                    embedding_model=deployment.settings.embedding_model,
                    encryption_key=key,
                    read_only=True,
                )
                try:
                    chunks = DocumentRetriever(fresh).retrieve(QUESTION).chunks
                    assert [c.text.strip() for c in chunks] == [
                        "Replacement policy for new customers."
                    ]
                finally:
                    fresh.close()
        finally:
            store.close()
        assert client.delete(f"/api/v1/workspaces/{workspace}").status_code == 204
        assert not root.exists()
        assert cache.stats()["invalidations"]["retire"] >= 1


@pytest.mark.parametrize("key", [None, KEY], ids=["plain", "keyed"])
@pytest.mark.parametrize("expiry", ["sweep", "before-sweep", "renewal", "during-retrieval"])
def test_streamlit_expiry_revokes_both_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: bytes | None, expiry: str
) -> None:
    """Expiry by sweep, lapse, refused renewal, or mid-retrieval revokes both warm readers.

    SEC-2 S5: the former ``chroma`` rows asserted a subset of this (no cache checks); Streamlit
    now refuses any backend but sqlite and ``DOCUMENT_INDEX_BACKEND=chroma`` fails closed.
    """
    pytest.importorskip("streamlit")
    from src.ui import upload_panel

    embedder = LookupEmbedder({"policy": [1, 0]})
    monkeypatch.setattr(upload_panel, "_get_embedder", lambda _: embedder)
    base = replace(_sqlite_settings(tmp_path, key), session_retention_hours=1)
    session = base.for_session(LOCAL_DEV_TENANT_ID, "a" * 32)
    directory = session.session_dir
    assert directory is not None
    touch_session_heartbeat(directory)
    store = upload_panel._open_document_store(session)
    store.replace_chunks(chunks_for([[1, 0]], embedder, prefix="policy"))
    first = upload_panel.SessionDocumentRetriever(store, session)
    second = upload_panel.SessionDocumentRetriever(
        upload_panel._open_document_store(session), session
    )
    try:
        assert first.retrieve("policy").chunks
        assert second.retrieve("policy").chunks
        cache = sqlite_index.get_vector_cache()
        assert cache.stats()["entries"] == 1
        old = time.time() - 7200
        heartbeat = directory / HEARTBEAT_FILENAME
        if expiry == "during-retrieval":
            original = DocumentRetriever.retrieve

            def expire_after_read(
                reader: DocumentRetriever,
                question: str,
                top_k: int,
                filters: RetrievalFilter | None,
            ) -> RetrievalResult:
                result = original(reader, question, top_k, filters)
                assert result.chunks
                os.utime(heartbeat, (old, old))
                return result

            monkeypatch.setattr(DocumentRetriever, "retrieve", expire_after_read)
        else:
            os.utime(heartbeat, (old, old))
        if expiry == "sweep":
            assert cleanup_stale_sessions(tmp_path, 1) == [directory.resolve()]
            assert not directory.exists()
        elif expiry == "renewal":
            assert not renew_session_heartbeat(directory, 1)
            assert heartbeat.stat().st_mtime < time.time() - 3600
        with pytest.raises(DocumentIndexError, match="index_retired"):
            second.retrieve("policy")
        assert not renew_session_heartbeat(directory, 1)
        assert cache.stats()["entries"] == 0
        assert cache.stats()["invalidations"]["retire"] == 1
        touch_session_heartbeat(directory)
        for reader in (first, second):
            with pytest.raises(DocumentIndexError, match="index_retired"):
                reader.retrieve("policy")
    finally:
        first.close()
        second.close()
