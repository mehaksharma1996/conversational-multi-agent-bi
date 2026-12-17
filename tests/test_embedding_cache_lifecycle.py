"""Deterministic retirement races using synthetic provider output only."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient

from apps.api.main import create_app
from src.documents.embedding import EmbeddingError
from src.documents.embedding_cache import CachingTextEmbedder, EmbeddingVectorCache
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.test_embedding_cache import CountingEmbedder, _pdf_bytes, _settings, _wrapper


class Paused(CountingEmbedder):
    array_native = True

    def __init__(self):
        super().__init__()
        self.started = Event()
        self.resume = Event()

    def embed_texts(self, texts):
        self.started.set()
        assert self.resume.wait(30)
        return [[1.0, 2.0] for _ in texts]

    def embed_array(self, texts):
        return np.array(self.embed_texts(texts))


@pytest.mark.parametrize("expire", [False, True])
def test_api_retirement_during_embedding(tmp_path, expire):
    provider = Paused()
    app = create_app(
        settings=replace(_settings(tmp_path), document_index_backend="sqlite"),
        embedder_factory=lambda _: provider,
    )
    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        workspace = client.post("/api/v1/workspaces").json()["id"]
        url = f"/api/v1/workspaces/{workspace}"
        repo = app.state.repository
        root = repo.workspace_dir(workspace, LOCAL_DEV_TENANT_ID)
        with patch.object(
            repo, "create_document_collection", wraps=repo.create_document_collection
        ) as publish:
            future = pool.submit(
                client.post,
                url + "/document-collections",
                files={"files": ("sample.pdf", _pdf_bytes(), "application/pdf")},
            )
            try:
                assert provider.started.wait(30)
                if expire:
                    deadline = repo.get_workspace(workspace, LOCAL_DEV_TENANT_ID).expires_at
                    with patch(
                        "apps.api.repository._now", return_value=deadline + timedelta(seconds=1)
                    ):
                        assert repo.purge_expired() == 1
                else:
                    assert client.delete(url).status_code == 204
            finally:
                provider.resume.set()
            response = future.result(timeout=30)
            assert (app.state.embedding_cache.entry_count, publish.call_count, root.exists()) == (
                0,
                0,
                False,
            )
            assert response.status_code in (404, 422)
            assert client.get(url).status_code == 404


@pytest.mark.parametrize("array", [False, True])
def test_purge_and_reuse_during_provider_call(array):
    cache = EmbeddingVectorCache(2)
    workers = [Paused(), Paused()]
    other = CountingEmbedder()
    _wrapper(other, tenant="other", cache=cache).embed_texts(["x"])
    with ThreadPoolExecutor(2) as pool:
        pending = []
        try:
            for worker in workers:
                wrapper = _wrapper(worker, cache)
                pending.append(
                    pool.submit(wrapper.embed_array if array else wrapper.embed_texts, ["x"])
                )
            assert all(worker.started.wait(30) for worker in workers)
            for _ in range(3):
                cache.delete_workspace("tenant-a", "workspace-a")
            fresh = CountingEmbedder()
            assert _wrapper(fresh, cache).embed_texts(["x"]) == [[1.0, 0.0]]
        finally:
            for worker in workers:
                worker.resume.set()
        for future in pending:
            with pytest.raises(EmbeddingError):
                future.result(timeout=30)
    assert _wrapper(fresh, cache).embed_texts(["x"]) == [[1.0, 0.0]]
    _wrapper(other, tenant="other", cache=cache).embed_texts(["x"])
    assert len(fresh.calls) == len(other.calls) == 1
    assert cache.entry_count == 2


def test_delete_after_worker_completion_cancels_publication_and_allows_retry(tmp_path):
    provider = CountingEmbedder()
    app = create_app(
        settings=replace(_settings(tmp_path), document_index_backend="sqlite"),
        embedder_factory=lambda _: provider,
    )
    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        workspace = client.post("/api/v1/workspaces").json()["id"]
        url = f"/api/v1/workspaces/{workspace}/document-collections"
        files = {"files": ("sample.pdf", _pdf_bytes(), "application/pdf")}
        first = client.post(url, files=files)
        assert first.status_code == 201
        original = app.state.document_service.index
        ready, resume = Event(), Event()

        def pause_after_write(command):
            result = original(command)
            ready.set()
            assert resume.wait(30)
            return result

        with patch.object(app.state.document_service, "index", pause_after_write):
            pending = pool.submit(client.post, url, files=files)
            try:
                assert ready.wait(30)
                assert len(provider.calls) == 1
                assert client.post(url, files=files).status_code == 409
                collection = first.json()["id"]
                assert (
                    client.delete(f"/api/v1/document-collections/{collection}").status_code == 204
                )
            finally:
                resume.set()
            assert pending.result(timeout=30).status_code == 404
        repo = app.state.repository
        assert repo.latest_document_collection_for_workspace(workspace, LOCAL_DEV_TENANT_ID) is None
        assert not repo._index_builds
        assert app.state.embedding_cache.entry_count == 0
        assert client.post(url, files=files).status_code == 201
        assert len(provider.calls) == 2
        assert client.delete(f"/api/v1/workspaces/{workspace}").status_code == 204


def test_bound_store_cannot_resume_after_invalidation_between_batches():
    cache = EmbeddingVectorCache(1)
    inner = CountingEmbedder()
    wrapper = CachingTextEmbedder(
        inner, cache, tenant_id="t", workspace_id="w", model_identity="m", bind_workspace=True
    )
    wrapper.embed_texts(["first"])
    cache.delete_workspace("t", "w")
    with pytest.raises(EmbeddingError):
        wrapper.embed_texts(["second"])
    assert inner.calls == [["first"]]
    assert not cache._generations


def test_purge_after_lookup_discards_cached_result():
    cache = EmbeddingVectorCache(1)
    inner = CountingEmbedder()
    _wrapper(inner, cache).embed_texts(["x"])
    wrapper = CachingTextEmbedder(
        inner,
        cache,
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        model_identity="model-a",
        observer=lambda *_: cache.delete_workspace("tenant-a", "workspace-a"),
    )
    with pytest.raises(EmbeddingError):
        wrapper.embed_texts(["x"])
    assert inner.calls == [["x"]]
    assert not cache.entry_count


def test_failed_calls_and_evictions_leave_no_generation_history():
    cache = EmbeddingVectorCache(1)
    inner = CountingEmbedder()
    for i in range(100):
        wrapper = _wrapper(inner, cache, workspace=str(i))
        wrapper.embed_texts(["ok"])
        with patch.object(inner, "embed_texts", side_effect=ValueError("synthetic")):
            with pytest.raises(ValueError, match="synthetic"):
                wrapper.embed_texts(["bad"])
    import gc

    gc.collect()
    assert cache.entry_count == 1
    assert not cache._generations
