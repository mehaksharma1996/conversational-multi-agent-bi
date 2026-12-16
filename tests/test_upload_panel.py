"""Tests for tenant-scoped session storage removal."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

# Streamlit is an optional, developer-only environment (requirements-streamlit.lock); these UI
# tests run there and in the CI streamlit-dev job, and skip in the production environment.
pytest.importorskip("streamlit")

from config.settings import Settings  # noqa: E402
from src.documents.index_types import LEGACY_INDEX_MESSAGE  # noqa: E402
from src.memory.session_keys import DOCUMENT_ERROR, DOCUMENT_RETRIEVER  # noqa: E402
from src.ui import upload_panel  # noqa: E402
from src.ui.upload_panel import (  # noqa: E402
    _legacy_index_notice,
    _remove_session_storage,
    _remove_table_storage,
)
from tests.test_utils import isolated_directory_path  # noqa: E402


def _settings_for(app_data_dir: Path, tenant_id: str, session_id: str) -> Settings:
    base = Settings(
        app_data_dir=app_data_dir,
        sqlite_db_path=app_data_dir / "sqlite" / "app.db",
        chroma_persist_dir=app_data_dir / "vectorstore",
        gemini_api_key=None,
        gemini_model="gemini-2.5-flash",
        embedding_model="all-MiniLM-L6-v2",
    )
    return base.for_session(tenant_id, session_id)


def _require_session_dir(settings: Settings) -> Path:
    assert settings.session_dir is not None
    return settings.session_dir


def test_remove_session_storage_never_touches_another_tenant() -> None:
    app_data_dir = isolated_directory_path("remove_session_storage")
    tenant_a = _settings_for(app_data_dir, "a" * 32, "c" * 32)
    tenant_b = _settings_for(app_data_dir, "b" * 32, "c" * 32)
    tenant_a_dir = _require_session_dir(tenant_a)
    tenant_b_dir = _require_session_dir(tenant_b)
    tenant_a_dir.mkdir(parents=True)
    tenant_b_dir.mkdir(parents=True)
    (tenant_a_dir / "marker.txt").write_text("a")
    (tenant_b_dir / "marker.txt").write_text("b")

    _remove_session_storage(tenant_a)

    assert not tenant_a_dir.exists()
    assert tenant_b_dir.exists()
    assert (tenant_b_dir / "marker.txt").read_text() == "b"


def test_remove_session_storage_is_a_no_op_when_directory_is_missing() -> None:
    app_data_dir = isolated_directory_path("remove_session_storage_missing")
    settings = _settings_for(app_data_dir, "a" * 32, "c" * 32)

    _remove_session_storage(settings)  # must not raise


def test_remove_session_storage_rejects_empty_tenant_id() -> None:
    """An empty tenant_id would otherwise collapse the path back to the
    pre-tenant flat layout (Path("x") / "" / "y" == Path("x/y")), silently
    reaching outside the current tenant's directory. It must be refused
    before any deletion happens.
    """
    app_data_dir = isolated_directory_path("remove_session_storage_empty_tenant")
    settings = _settings_for(app_data_dir, "a" * 32, "c" * 32)
    settings_dir = _require_session_dir(settings)
    settings_dir.mkdir(parents=True)
    flat_layout_dir = app_data_dir / "sessions" / ("c" * 32)
    tampered = replace(settings, tenant_id="")

    with pytest.raises(ValueError):
        _remove_session_storage(tampered)

    assert settings_dir.exists()
    assert not flat_layout_dir.exists()


def test_remove_table_storage_only_removes_the_current_tenants_database() -> None:
    app_data_dir = isolated_directory_path("remove_table_storage")
    tenant_a = _settings_for(app_data_dir, "a" * 32, "c" * 32)
    tenant_b = _settings_for(app_data_dir, "b" * 32, "c" * 32)
    tenant_a.sqlite_db_path.parent.mkdir(parents=True)
    tenant_b.sqlite_db_path.parent.mkdir(parents=True)
    tenant_a.sqlite_db_path.write_bytes(b"a")
    tenant_b.sqlite_db_path.write_bytes(b"b")

    _remove_table_storage(tenant_a)

    assert not tenant_a.sqlite_db_path.exists()
    assert tenant_b.sqlite_db_path.exists()


# --- SEC-2 S4: a session holding a retired Chroma index (contract section 11) ---------------------

LEGACY_BYTES = b"legacy bytes that are not a database"


def _legacy_session(name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Settings, Path]:
    settings = _settings_for(isolated_directory_path(name), "a" * 32, "c" * 32)
    legacy = _require_session_dir(settings) / "vectorstore" / "chroma.sqlite3"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(LEGACY_BYTES)

    def never_open(*args: object, **kwargs: object) -> None:
        raise AssertionError("the legacy index must not be opened")

    monkeypatch.setattr(upload_panel, "open_document_index", never_open)
    return settings, legacy


def test_a_legacy_session_index_shows_the_reupload_message_without_opening_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, legacy = _legacy_session("legacy_session_notice", monkeypatch)
    assert settings.document_index_backend == "sqlite"

    assert _legacy_index_notice(settings) == LEGACY_INDEX_MESSAGE
    assert legacy.read_bytes() == LEGACY_BYTES
    assert not (_require_session_dir(settings) / "docindex").exists()


def test_the_legacy_notice_clears_once_a_sqlite_index_exists_or_chroma_is_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, _ = _legacy_session("legacy_session_cleared", monkeypatch)
    # The explicit rollback backend still uses its own directory, so no notice.
    assert _legacy_index_notice(replace(settings, document_index_backend="chroma")) is None

    current = _require_session_dir(settings) / "docindex" / "index.sqlite3"
    current.parent.mkdir()
    current.write_bytes(b"")
    assert _legacy_index_notice(settings) is None


def test_a_session_without_a_legacy_index_shows_no_notice() -> None:
    settings = _settings_for(isolated_directory_path("legacy_session_none"), "a" * 32, "c" * 32)
    assert _legacy_index_notice(settings) is None


def test_a_wrong_key_session_index_fails_closed_without_the_legacy_text_or_a_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable sqlite index is never reported as legacy, overwritten or disclosed (S4)."""
    from src.documents.sqlite_index import VectorCache
    from tests.document_index_support import LookupEmbedder, chunks_for, open_store

    right, wrong = bytes(range(32)), bytes(range(1, 33))
    settings = replace(
        _settings_for(isolated_directory_path("wrong_key_session"), "a" * 32, "c" * 32),
        sqlite_encryption_key=wrong,
    )
    path = _require_session_dir(settings) / "docindex" / "index.sqlite3"
    path.parent.mkdir(parents=True)
    embedder = LookupEmbedder()
    store = open_store(
        path,
        embedder,
        cache=VectorCache(64),
        scope=f"streamlit/{settings.session_id}",
        key=right,
        model=settings.embedding_model,
    )
    store.replace_chunks(chunks_for([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], embedder))
    store.close()
    before = path.read_bytes()

    shown: list[str] = []
    fake_st: Any = SimpleNamespace(session_state={}, error=shown.append)
    monkeypatch.setattr(upload_panel, "st", fake_st)
    page = SimpleNamespace(text="text", page_number=1)
    monkeypatch.setattr(upload_panel, "count_pdf_pages", lambda **_: 1)
    monkeypatch.setattr(
        upload_panel,
        "load_pdf_file",
        lambda **kwargs: SimpleNamespace(pages=[page], filename=kwargs["filename"]),
    )
    monkeypatch.setattr(
        upload_panel,
        "chunk_document_pages",
        lambda *a, **k: chunks_for([[0.0, 0.0, 1.0]], embedder),
    )
    monkeypatch.setattr(upload_panel, "_get_embedder", lambda name: embedder)

    upload_panel._handle_pdf_uploads([("new.pdf", b"%PDF-1.4")], settings, (("new.pdf", "x"),))

    error = fake_st.session_state[DOCUMENT_ERROR]
    assert error.startswith("Could not index PDF document(s). Reference: ")
    assert shown == [error]
    assert LEGACY_INDEX_MESSAGE not in error
    for secret in (str(path), str(settings.session_dir), right.hex(), wrong.hex(), "sqlite"):
        assert secret not in error
    assert DOCUMENT_RETRIEVER not in fake_st.session_state
    assert path.read_bytes() == before
