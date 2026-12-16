"""SEC-2 S2: backend selection, configuration, key enforcement and generation consistency.

Contract sections 5.1 (item 9), 8 (layers 1 and 2) and 12 (SEC-2 S2 acceptance and negative
controls). Every case is offline and deterministic; keys are synthetic.
"""

from __future__ import annotations

import os
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import src.documents.sqlite_index as sqlite_index
from config import settings as settings_module
from config.settings import Settings, get_settings
from packages.observability import ALLOWED_ATTRIBUTES
from packages.observability.errors import error_category
from packages.observability.telemetry import sanitize_attributes
from packages.retrieval import DocumentApplicationService, IndexDocumentsCommand
from src.agents.rag_agent import RAGAgentError, answer_with_documents
from src.documents.chunker import DocumentChunk
from src.documents.index_selection import (
    CHROMA_DIRECTORY,
    SQLITE_DIRECTORY,
    index_cache_metric_samples,
    index_directory,
    open_document_index,
    sqlite_index_path,
)
from src.documents.index_types import DocumentIndexError, IndexGenerationChanged, RetrievedChunk
from src.documents.retriever import DocumentRetriever, RetrievalFilter
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache
from src.llm.base import LLMResponse
from tests.document_index_support import MODEL, SCOPE, LookupEmbedder, chunks_for

KEY = bytes.fromhex("5a" * 32)
OTHER_KEY = bytes.fromhex("a5" * 32)
_INDEX_ENV = (
    "DOCUMENT_INDEX_BACKEND",
    "DOCUMENT_INDEX_DIR",
    "DOCUMENT_INDEX_CACHE_MAX_MB",
    "CHROMA_PERSIST_DIR",
    "API_AUTH_MODE",
    "APP_ENCRYPTION_KEY",
    "OIDC_ISSUER_URL",
    "OIDC_AUDIENCE",
    "OIDC_JWKS_URL",
    "POSTGRES_DSN",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in _INDEX_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    return monkeypatch


def _oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_AUTH_MODE", "oidc")
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://identity.example.test")
    monkeypatch.setenv("OIDC_AUDIENCE", "bi-api")
    monkeypatch.setenv("OIDC_JWKS_URL", "https://identity.example.test/jwks")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base = Settings(
        app_data_dir=tmp_path,
        sqlite_db_path=tmp_path / "sqlite" / "app.db",
        gemini_api_key=None,
        gemini_model="fake-model",
        embedding_model=MODEL,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


# --- configuration (C1) ----------


@pytest.mark.parametrize("backend", ["sqlite"])
def test_supported_backends_are_selected_explicitly(clean_env, backend: str) -> None:
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", f"  {backend.upper()} ")
    settings = get_settings()
    assert settings.document_index_backend == backend
    assert settings.document_index_dir == Path(os.environ["APP_DATA_DIR"]) / "docindex"
    assert settings.document_index_cache_max_mb == 256


def test_default_backend_is_sqlite(clean_env) -> None:
    """SEC-2 S4 cutover: an unset DOCUMENT_INDEX_BACKEND selects sqlite, never chroma."""
    settings = get_settings()
    assert settings.document_index_backend == "sqlite"
    defaults = {field.name: field.default for field in dataclass_fields(Settings)}
    assert defaults["document_index_backend"] == "sqlite"
    assert IndexDocumentsCommand.__dataclass_fields__["index_backend"].default == "sqlite"


@pytest.mark.parametrize("value", ["faiss", "sqlite3", "Chroma-legacy", ""])
def test_an_unknown_backend_fails_closed(clean_env, value: str) -> None:
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", value or " ")
    if not value:
        # A blank value is not "unset": it is unknown and must not fall back to a default.
        with pytest.raises(ValueError, match="DOCUMENT_INDEX_BACKEND"):
            get_settings()
        return
    with pytest.raises(ValueError, match="DOCUMENT_INDEX_BACKEND must be"):
        get_settings()


@pytest.mark.parametrize("value", ["31", "4097", "0", "-1", "lots", "256.5"])
def test_an_out_of_range_cache_ceiling_fails_closed(clean_env, value: str) -> None:
    clean_env.setenv("DOCUMENT_INDEX_CACHE_MAX_MB", value)
    with pytest.raises(ValueError, match="DOCUMENT_INDEX_CACHE_MAX_MB"):
        get_settings()


@pytest.mark.parametrize("value", ["32", "4096"])
def test_cache_ceiling_bounds_are_inclusive(clean_env, value: str) -> None:
    clean_env.setenv("DOCUMENT_INDEX_CACHE_MAX_MB", value)
    assert get_settings().document_index_cache_max_mb == int(value)


def test_settings_cache_bounds_equal_the_store_bounds() -> None:
    # Settings never import NumPy, so the range is duplicated; this keeps the copies equal.
    assert settings_module.DOCUMENT_INDEX_CACHE_DEFAULT_MB == sqlite_index.DEFAULT_CACHE_MAX_MB
    assert settings_module.DOCUMENT_INDEX_CACHE_MIN_MB == sqlite_index.MIN_CACHE_MAX_MB
    assert settings_module.DOCUMENT_INDEX_CACHE_MAX_MB == sqlite_index.MAX_CACHE_MAX_MB


def test_the_renamed_variable_never_configures_the_sqlite_backend(clean_env, tmp_path) -> None:
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", "sqlite")
    clean_env.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "old"))
    with pytest.raises(ValueError, match="DOCUMENT_INDEX_DIR") as raised:
        get_settings()
    assert str(tmp_path) not in str(raised.value)


def test_the_removed_chroma_backend_fails_closed_with_a_message(clean_env) -> None:
    """SEC-2 S5 (contract section 12): ``chroma`` is refused at startup, naming the default."""
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", "chroma")
    with pytest.raises(ValueError, match="DOCUMENT_INDEX_BACKEND=chroma was removed") as raised:
        get_settings()
    assert "sqlite" in str(raised.value) and "uploaded again" in str(raised.value)


@pytest.mark.parametrize("backend", ["sqlite", "pgvector", "chroma"])
def test_the_retired_chroma_variable_fails_closed_under_every_backend(
    clean_env, tmp_path, backend: str
) -> None:
    """CHROMA_PERSIST_DIR is never silently ignored; the message names its replacement."""
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", backend)
    clean_env.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "old"))
    with pytest.raises(ValueError, match="CHROMA_PERSIST_DIR") as raised:
        get_settings()
    assert "DOCUMENT_INDEX_DIR" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)


def test_document_index_dir_is_configurable_and_per_session(clean_env, tmp_path) -> None:
    clean_env.setenv("DOCUMENT_INDEX_DIR", str(tmp_path / "indexes"))
    settings = get_settings()
    assert settings.document_index_dir == tmp_path / "indexes"
    session = settings.for_session("a" * 32, "b" * 32)
    assert session.document_index_dir == session.session_dir / "docindex"  # type: ignore[operator]
    assert not hasattr(session, "chroma_persist_dir")  # SEC-2 S5: no Chroma directory setting


# --- encryption enforcement (C3) ----------


def test_oidc_without_a_key_refuses_to_start_and_names_only_the_variable(clean_env) -> None:
    _oidc(clean_env)
    with pytest.raises(ValueError, match="APP_ENCRYPTION_KEY") as raised:
        get_settings()
    assert "confidential production" in str(raised.value)


@pytest.mark.parametrize("backend", ["sqlite", "pgvector", "chroma"])
def test_no_backend_choice_bypasses_the_startup_key_check(clean_env, backend: str) -> None:
    _oidc(clean_env)
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", backend)
    with pytest.raises(ValueError, match="APP_ENCRYPTION_KEY"):
        get_settings()


def test_oidc_with_a_valid_key_starts(clean_env) -> None:
    _oidc(clean_env)
    clean_env.setenv("APP_ENCRYPTION_KEY", KEY.hex())
    settings = get_settings()
    assert settings.confidential_production and settings.document_index_encryption_required


@pytest.mark.parametrize("value", ["zz" * 32, "5a" * 31, "5a" * 33])
def test_a_malformed_key_fails_without_echoing_it(clean_env, value: str) -> None:
    _oidc(clean_env)
    clean_env.setenv("APP_ENCRYPTION_KEY", value)
    with pytest.raises(ValueError, match="APP_ENCRYPTION_KEY") as raised:
        get_settings()
    assert value not in str(raised.value)


def test_local_mode_without_a_key_starts(clean_env) -> None:
    clean_env.setenv("DOCUMENT_INDEX_BACKEND", "sqlite")
    settings = get_settings()
    assert not settings.confidential_production
    assert not settings.document_index_encryption_required
    assert not settings.document_index_encrypted


def test_create_app_enforces_the_key_for_directly_built_settings(tmp_path) -> None:
    """Negative control: removing the startup check from create_app makes this fail."""
    from apps.api.main import create_app

    settings = _settings(
        tmp_path,
        api_auth_mode="oidc",
        oidc_issuer_url="https://identity.example.test",
        oidc_audience="bi-api",
        oidc_jwks_url="https://identity.example.test/jwks",
    )
    with pytest.raises(ValueError, match="APP_ENCRYPTION_KEY"):
        create_app(settings=settings)


def test_a_wrong_length_key_in_direct_settings_fails(tmp_path) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        _settings(tmp_path, sqlite_encryption_key=b"short").validate_encryption_configuration()


# --- the selector (C1, C3) ----------


def test_backend_directories_never_overlap(tmp_path: Path) -> None:
    assert index_directory(tmp_path, "sqlite") == (tmp_path / SQLITE_DIRECTORY).resolve()
    assert index_directory(tmp_path, "pgvector") == (tmp_path / CHROMA_DIRECTORY).resolve()
    assert SQLITE_DIRECTORY != CHROMA_DIRECTORY
    with pytest.raises(ValueError, match="Unknown document index backend"):
        index_directory(tmp_path, "chroma")  # SEC-2 S5: the backend was removed
    with pytest.raises(ValueError, match="Unknown document index backend"):
        index_directory(tmp_path, "faiss")


def test_an_index_directory_that_leaves_the_workspace_fails_closed(tmp_path: Path) -> None:
    """Negative control: a path outside the workspace (a planted link) is never followed."""
    workspace = tmp_path / "ws"
    elsewhere = tmp_path / "elsewhere"
    workspace.mkdir()
    elsewhere.mkdir()
    try:
        (workspace / SQLITE_DIRECTORY).symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link needs a privilege this platform did not grant")
    with pytest.raises(ValueError, match="outside its workspace"):
        index_directory(workspace, "sqlite")


def test_an_unknown_backend_is_refused_by_the_selector(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown document index backend"):
        open_document_index(
            "faiss",
            directory=tmp_path,
            embedder=LookupEmbedder(),
            embedding_model=MODEL,
            scope=SCOPE,
        )


def test_sqlite_needs_a_scope(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="scope"):
        open_document_index(
            "sqlite", directory=tmp_path, embedder=LookupEmbedder(), embedding_model=MODEL, scope=""
        )


def test_key_required_without_a_key_creates_no_file(tmp_path: Path) -> None:
    directory = tmp_path / SQLITE_DIRECTORY
    with pytest.raises(DocumentIndexError) as raised:
        open_document_index(
            "sqlite",
            directory=directory,
            embedder=LookupEmbedder(),
            embedding_model=MODEL,
            scope=SCOPE,
            encryption_required=True,
            cache=VectorCache(32),
        )
    assert raised.value.category == "index_key_required"
    assert not directory.exists()


def test_an_operator_named_file_is_only_ever_opened_read_only(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="read-only"):
        open_document_index(
            "sqlite",
            directory=tmp_path,
            embedder=LookupEmbedder(),
            embedding_model=MODEL,
            scope=SCOPE,
            index_file=tmp_path / "operator.sqlite3",
        )


def _store(directory: Path, embedder: LookupEmbedder, **kwargs: object) -> SqliteDocumentStore:
    store = open_document_index(
        "sqlite",
        directory=directory,
        embedder=embedder,
        embedding_model=MODEL,
        scope=SCOPE,
        cache=kwargs.pop("cache", VectorCache(32)),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )
    assert isinstance(store, SqliteDocumentStore)
    return store


def test_sqlite_never_touches_a_chroma_directory(tmp_path: Path) -> None:
    chroma = tmp_path / CHROMA_DIRECTORY
    chroma.mkdir()
    (chroma / "chroma.sqlite3").write_bytes(b"legacy")
    embedder = LookupEmbedder()
    store = _store(index_directory(tmp_path, "sqlite"), embedder)
    store.replace_chunks(chunks_for(np.eye(3), embedder))
    store.close()
    assert sqlite_index_path(tmp_path / SQLITE_DIRECTORY).is_file()
    assert sorted(path.name for path in chroma.iterdir()) == ["chroma.sqlite3"]
    assert (chroma / "chroma.sqlite3").read_bytes() == b"legacy"


@pytest.mark.parametrize(
    ("written_with", "opened_with"),
    [(KEY, OTHER_KEY), (KEY, None), (None, KEY)],
    ids=["wrong_key", "missing_key", "plaintext_under_key"],
)
def test_incorrect_or_missing_keys_fail_safely_and_keep_the_file(
    tmp_path: Path, written_with: bytes | None, opened_with: bytes | None
) -> None:
    embedder = LookupEmbedder()
    directory = tmp_path / SQLITE_DIRECTORY
    store = _store(directory, embedder, encryption_key=written_with)
    store.replace_chunks(chunks_for(np.eye(3), embedder))
    store.close()
    before = sqlite_index_path(directory).read_bytes()

    with pytest.raises(DocumentIndexError) as raised:
        _store(directory, embedder, encryption_key=opened_with)

    assert raised.value.category == "index_key_mismatch"
    assert sqlite_index_path(directory).read_bytes() == before


# --- ingestion and retrieval through the application service (C2) ----------


def _command(
    directory: Path, backend: str = "sqlite", **overrides: object
) -> IndexDocumentsCommand:
    command = IndexDocumentsCommand(
        documents=(),
        persist_dir=directory,
        embedding_model=MODEL,
        max_pages=10,
        max_chunks=100,
        retrieval_top_k=2,
        retrieval_max_distance=None,
        index_backend=backend,
        index_scope=SCOPE,
    )
    return replace(command, **overrides)  # type: ignore[arg-type]


def test_the_service_reopens_a_keyed_sqlite_index_and_verifies_its_size(tmp_path: Path) -> None:
    embedder = LookupEmbedder()
    directory = index_directory(tmp_path, "sqlite")
    store = _store(directory, embedder, encryption_key=KEY, cache=sqlite_index.get_vector_cache())
    store.replace_chunks(chunks_for(np.eye(3), embedder))
    store.close()
    service = DocumentApplicationService(lambda _model: embedder)

    retriever = service.open_existing(
        _command(directory, encryption_key=KEY, encryption_required=True), 3
    )
    embedder.vectors["question"] = [1.0, 0.0, 0.0]
    try:
        assert retriever.retrieve("question", top_k=1).chunks[0].text == "c0"
        with pytest.raises(ValueError, match="does not match"):
            service.open_existing(_command(directory, encryption_key=KEY), 4)
    finally:
        retriever.close()


def test_the_service_refuses_an_unkeyed_store_when_a_key_is_required(tmp_path: Path) -> None:
    service = DocumentApplicationService(lambda _model: LookupEmbedder())
    with pytest.raises(DocumentIndexError) as raised:
        service.open_existing(_command(tmp_path / SQLITE_DIRECTORY, encryption_required=True), 0)
    assert raised.value.category == "index_key_required"


def test_the_service_still_refuses_an_unknown_backend(tmp_path: Path) -> None:
    service = DocumentApplicationService(lambda _model: LookupEmbedder())
    with pytest.raises(ValueError, match="Unknown document index backend"):
        service.open_existing(_command(tmp_path, backend="faiss"), 0)


# --- generation-consistent dense and hybrid retrieval (C4) ----------


def _hybrid_store(tmp_path: Path) -> tuple[SqliteDocumentStore, LookupEmbedder]:
    embedder = LookupEmbedder()
    store = _store(tmp_path / SQLITE_DIRECTORY, embedder)
    texts = ["alpha approval policy", "beta refund policy", "gamma vendor audit"]
    for text, vector in zip(texts, np.eye(3), strict=True):
        embedder.vectors[text] = vector
    embedder.vectors["approval policy"] = [1.0, 0.2, 0.0]
    store.replace_chunks(
        [
            DocumentChunk(id=f"g1-{i}", text=text, metadata={"filename": "a.pdf", "gen": 1})
            for i, text in enumerate(texts)
        ]
    )
    return store, embedder


def _reference_row_digest(digest: Any, row: tuple[Any, ...]) -> None:
    """The documented framing, field by field, independent of the store's implementation."""
    position, chunk_id, filename, content, metadata, embedding = row
    fields = (
        b"row",
        int(position).to_bytes(8, "big"),
        chunk_id.encode("utf-8"),
        b"\x00" if filename is None else b"\x01" + filename.encode("utf-8"),
        content.encode("utf-8"),
        metadata.encode("utf-8"),
        embedding,
    )
    for field in fields:
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_the_stored_digest_matches_an_independent_framing(
    tmp_path: Path, key: bytes | None
) -> None:
    """The single-update row digest (S2 optimisation) hashes exactly the documented stream."""
    embedder = LookupEmbedder()
    cache = VectorCache(64)
    store = _store(tmp_path / SQLITE_DIRECTORY, embedder, cache=cache, encryption_key=key)
    vectors = np.random.default_rng(7).standard_normal((40, 3))
    names = [None if i % 7 == 0 else f"f{i % 3}.pdf" for i in range(40)]
    store.replace_chunks(chunks_for(vectors, embedder, filenames=names))
    connection = store._connection
    meta = store._read_meta(connection)
    rows = connection.execute(
        "SELECT position, chunk_id, filename, content, metadata, embedding FROM chunks "
        "ORDER BY position"
    ).fetchall()
    reference = sqlite_index._digest_start(meta)
    for row in rows:
        _reference_row_digest(reference, row)
    assert reference.hexdigest() == meta.content_digest
    store.close()


@pytest.mark.parametrize("key", [None, KEY], ids=["plaintext", "keyed"])
def test_each_store_connection_caps_its_sqlite_page_cache(
    tmp_path: Path, key: bytes | None
) -> None:
    """P12: SQLite's native page cache per open index is capped; it is outside the ceiling."""
    embedder = LookupEmbedder()
    writer = _store(tmp_path / SQLITE_DIRECTORY, embedder, encryption_key=key)
    writer.replace_chunks(chunks_for(np.eye(3), embedder))
    reader = open_document_index(
        "sqlite",
        directory=tmp_path / SQLITE_DIRECTORY,
        embedder=embedder,
        embedding_model=MODEL,
        scope=SCOPE,
        encryption_key=key,
        read_only=True,
    )
    for store in (writer, reader):
        assert isinstance(store, SqliteDocumentStore)
        size = int(store._connection.execute("PRAGMA cache_size").fetchone()[0])
        assert size == -sqlite_index.PAGE_CACHE_KIB
        store.close()


def _replace_with_generation(
    store: SqliteDocumentStore, embedder: LookupEmbedder, gen: int
) -> None:
    texts = [f"alpha approval policy v{gen}", f"beta refund policy v{gen}"]
    for text, vector in zip(texts, np.eye(3)[:2], strict=True):
        embedder.vectors[text] = vector
    store.replace_chunks(
        [
            DocumentChunk(id=f"g{gen}-{i}", text=text, metadata={"filename": "a.pdf", "gen": gen})
            for i, text in enumerate(texts)
        ]
    )


def _generations(chunks: list[RetrievedChunk]) -> set[object]:
    return {chunk.metadata["gen"] for chunk in chunks}


def test_a_replacement_between_dense_and_lexical_retries_once(tmp_path: Path, monkeypatch) -> None:
    store, embedder = _hybrid_store(tmp_path)
    retriever = DocumentRetriever(store, max_distance=None, default_top_k=3)
    real_lexical = store.lexical_search
    injected = {"count": 0}

    def replace_first(*args, **kwargs):
        if injected["count"] == 0:
            injected["count"] += 1
            _replace_with_generation(store, embedder, 2)
        return real_lexical(*args, **kwargs)

    monkeypatch.setattr(store, "lexical_search", replace_first)
    result = retriever.retrieve("approval policy", top_k=3)

    assert result.chunks and _generations(result.chunks) == {2}
    assert result.generation_retries == 1 and not result.generation_conflict
    store.close()


def test_a_replacement_on_every_attempt_yields_no_evidence_never_a_mix(
    tmp_path: Path, monkeypatch
) -> None:
    store, embedder = _hybrid_store(tmp_path)
    retriever = DocumentRetriever(store, max_distance=None, default_top_k=3)
    real_lexical = store.lexical_search
    generation = {"next": 2}

    def always_replace(*args, **kwargs):
        _replace_with_generation(store, embedder, generation["next"])
        generation["next"] += 1
        return real_lexical(*args, **kwargs)

    monkeypatch.setattr(store, "lexical_search", always_replace)
    result = retriever.retrieve("approval policy", top_k=3)

    assert result.chunks == [] and result.generation_conflict
    assert generation["next"] == 4  # exactly two attempts, then no evidence
    store.close()


def test_a_replacement_after_fusion_is_caught_by_the_final_check(
    tmp_path: Path, monkeypatch
) -> None:
    store, embedder = _hybrid_store(tmp_path)
    retriever = DocumentRetriever(store, max_distance=None, default_top_k=3)
    real_generation = store.current_generation
    reads = {"count": 0}

    def generation_then_replace() -> int:
        reads["count"] += 1
        if reads["count"] == 2:  # the check after the first attempt's fusion
            _replace_with_generation(store, embedder, 2)
        return real_generation()

    monkeypatch.setattr(store, "current_generation", generation_then_replace)
    result = retriever.retrieve("approval policy", top_k=3)

    assert _generations(result.chunks) == {2} and result.generation_retries == 1
    store.close()


def test_dense_only_retrieval_is_generation_checked_too(tmp_path: Path, monkeypatch) -> None:
    store, embedder = _hybrid_store(tmp_path)
    retriever = DocumentRetriever(store, max_distance=None, default_top_k=3, hybrid=False)
    real_query = store.query
    calls = {"count": 0}

    def stale_query(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            _replace_with_generation(store, embedder, 2)
        return real_query(*args, **kwargs)

    monkeypatch.setattr(store, "query", stale_query)
    result = retriever.retrieve("approval policy", top_k=3)

    assert _generations(result.chunks) == {2} and result.generation_retries == 1
    store.close()


def test_filtered_and_page_range_retrieval_keep_one_generation(tmp_path: Path) -> None:
    store, _ = _hybrid_store(tmp_path)
    retriever = DocumentRetriever(store, max_distance=None, default_top_k=3)
    result = retriever.retrieve(
        "approval policy", top_k=3, filters=RetrievalFilter(filename="a.pdf", page_min=1)
    )
    assert result.generation_retries == 0 and not result.generation_conflict
    store.close()


def test_a_retired_index_answers_nothing_through_the_retriever(tmp_path: Path) -> None:
    store, embedder = _hybrid_store(tmp_path)
    other = _store(tmp_path / SQLITE_DIRECTORY, embedder, cache=store._cache)
    retriever = DocumentRetriever(other, max_distance=None, default_top_k=3)
    assert retriever.retrieve("approval policy").chunks

    DocumentRetriever(store).retire()

    with pytest.raises(DocumentIndexError) as raised:
        retriever.retrieve("approval policy")
    assert raised.value.category == "index_retired"
    other.close()
    store.close()


# --- the answer path: no evidence, no model call (section 6) ----------


class _RecordingLLM:
    provider = "recording"
    model = "recording"
    configured = True

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, prompt: str) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text="Source 1", model=self.model, provider=self.provider)


class _FailingRetriever:
    def __init__(self, failure: BaseException | None = None, conflict: bool = False) -> None:
        self._failure = failure
        self._conflict = conflict

    def retrieve(self, question: str, top_k: int = 4):
        from src.documents.retriever import RetrievalResult

        if self._failure is not None:
            raise self._failure
        return RetrievalResult(question=question, chunks=[], generation_conflict=self._conflict)


@pytest.mark.parametrize(
    "category",
    [
        "index_unreadable",
        "index_scope_mismatch",
        "index_model_mismatch",
        "index_key_mismatch",
        "index_retired",
        "index_resource_exhausted",
    ],
)
def test_every_index_failure_refuses_without_a_model_call(category: str) -> None:
    llm = _RecordingLLM()
    with pytest.raises(RAGAgentError) as raised:
        answer_with_documents("q", _FailingRetriever(DocumentIndexError(category)), llm)
    assert llm.calls == 0
    assert raised.value.index_failure == category
    assert error_category(raised.value) == "retrieval_or_grounding"
    assert error_category(DocumentIndexError(category)) == "retrieval_or_grounding"


def test_a_generation_conflict_refuses_without_a_model_call() -> None:
    llm = _RecordingLLM()
    with pytest.raises(RAGAgentError) as raised:
        answer_with_documents("q", _FailingRetriever(conflict=True), llm)
    assert llm.calls == 0 and raised.value.generation_conflict
    assert error_category(IndexGenerationChanged()) == "retrieval_or_grounding"


# --- telemetry allowlist (C5) ----------


def test_cache_metrics_are_content_free_with_fixed_labels(tmp_path: Path) -> None:
    cache = VectorCache(32)
    embedder = LookupEmbedder()
    canary_file = "CANARY-FILE-9d41.pdf"
    canary_text = "CANARY-TEXT-0c77"
    store = _store(tmp_path / SQLITE_DIRECTORY, embedder, cache=cache)
    embedder.vectors[canary_text] = [1.0, 0.0, 0.0]
    store.replace_chunks(
        [DocumentChunk(id="canary-id", text=canary_text, metadata={"filename": canary_file})]
    )
    store.query(canary_text, top_k=1)  # a load
    store.retire()  # a retirement

    samples = index_cache_metric_samples(cache)

    assert set(samples) == {"operations", "invalidations", "bytes", "entries", "last_load_ms"}
    assert samples["operations"][(("operation", "loads"),)] == 1
    assert samples["invalidations"][(("reason", "retire"),)] == 1
    assert set(samples["bytes"]) == {(("state", "in_use"),), (("state", "ceiling"),)}
    allowed_labels = {
        "operation": {"hits", "misses", "loads", "evictions", "admission_rejected"},
        "reason": {"replace", "reset", "retire", "commit_unknown", "integrity", "close"},
        "state": {"in_use", "ceiling"},
    }
    for family in samples.values():
        for labels, value in family.items():
            assert isinstance(value, float)
            for label, token in labels:
                assert token in allowed_labels[label]
    rendered = repr(samples)
    for canary in (canary_file, canary_text, "canary-id", SCOPE, str(tmp_path)):
        assert canary not in rendered
    assert "peak" not in rendered


def test_cache_counters_are_not_request_attributes() -> None:
    """Process-wide, cross-tenant aggregates never ride on a tenant's request span."""
    assert not any(name.startswith("index_cache_") for name in ALLOWED_ATTRIBUTES)
    kept, dropped = sanitize_attributes({"index_cache_hits": 3, "index_cache_entries": 1})
    assert kept == {} and dropped == 2


@pytest.mark.parametrize(
    "name",
    ["document_index_backend", "document_index_encrypted", "document_index_failure"],
)
def test_document_index_state_attributes_are_allowlisted(name: str) -> None:
    assert name in ALLOWED_ATTRIBUTES
    # Free text never survives a token attribute (no path, filename or message).
    kept, dropped = sanitize_attributes({name: "C:/data/ws_1/docindex/index.sqlite3 x"})
    assert kept == {} and dropped == 1
