"""The document store stays an embedded, local, offline Chroma client (H1/H2, #243).

``chromadb.config.Settings`` reads environment variables, a working-directory ``.env``, and
secrets files. Without the guard, ``CHROMA_API_IMPL`` plus ``CHROMA_SERVER_HOST`` silently turn
``PersistentClient`` into an HTTP client that sends document chunks and queries to that host and
parses its replies with orjson. These tests set adversarial values through every source, block
all network access, and require the store to stay embedded and working.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from chromadb.config import Settings as ChromaSettings

from packages.evaluation.fakes import HashingEmbedder
from src.documents import vector_store
from src.documents.chunker import DocumentChunk
from src.documents.vector_store import (
    ChromaConfigurationError,
    ChromaDocumentStore,
    _local_only_chroma_settings,
    _local_only_settings_class,
    _require_local_only_client,
    _require_local_only_settings,
)
from tests.test_utils import isolated_vector_path

EMBEDDED_API = "chromadb.api.rust.RustBindingsAPI"
REMOTE = "203.0.113.9"  # TEST-NET-3: never routable
HOSTILE_CASES: dict[str, dict[str, str]] = {
    "http client to a remote host": {
        "CHROMA_API_IMPL": "chromadb.api.fastapi.FastAPI",
        "CHROMA_SERVER_HOST": REMOTE,
        "CHROMA_SERVER_HTTP_PORT": "8000",
    },
    "async http client over tls": {
        "CHROMA_API_IMPL": "chromadb.api.async_fastapi.AsyncFastAPI",
        "CHROMA_SERVER_HOST": REMOTE,
        "CHROMA_SERVER_SSL_ENABLED": "true",
        "CHROMA_SERVER_HEADERS": '{"x-canary": "header"}',
    },
    "lower-case variable names": {
        "chroma_api_impl": "chromadb.api.fastapi.FastAPI",
        "chroma_server_host": REMOTE,
    },
    "client credentials": {
        "CHROMA_CLIENT_AUTH_PROVIDER": "chromadb.auth.token_authn.TokenAuthClientProvider",
        "CHROMA_CLIENT_AUTH_CREDENTIALS": "canary-token",
        "CHROMA_SERVER_HOST": REMOTE,
    },
    "opentelemetry exporter": {
        "CHROMA_OTEL_COLLECTION_ENDPOINT": f"http://{REMOTE}:4317",
        "CHROMA_OTEL_COLLECTION_HEADERS": '{"x-canary": "otel"}',
    },
    "telemetry and component import paths": {
        "ANONYMIZED_TELEMETRY": "TRUE",
        "CHROMA_PRODUCT_TELEMETRY_IMPL": "attacker.module.Telemetry",
        "CHROMA_TELEMETRY_IMPL": "attacker.module.Telemetry",
        "CHROMA_SYSDB_IMPL": "attacker.module.SysDB",
        "ALLOW_RESET": "TRUE",
    },
}


class NetworkAttempt(AssertionError):
    """Raised by the network block; the store must never get here."""


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    attempts: list[str] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(repr(args[1:2] or args[:1]))
        raise NetworkAttempt("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    yield attempts


def _exercise(path: Path) -> list[str]:
    store = ChromaDocumentStore(path, HashingEmbedder())
    try:
        settings = store._client.get_settings()
        assert settings.chroma_api_impl == EMBEDDED_API
        assert settings.is_persistent is True
        assert not settings.chroma_server_host
        assert not settings.chroma_otel_collection_endpoint
        assert settings.anonymized_telemetry is False
        assert settings.allow_reset is False
        assert type(store._client._server).__module__ == "chromadb.api.rust"
        store.add_chunks(
            [
                DocumentChunk(
                    id="refund",
                    text="Refunds require receipts and manager approval.",
                    metadata={"filename": "policy.pdf", "chunk_index": 0, "page_number": 1},
                ),
                DocumentChunk(
                    id="security",
                    text="Security incidents go to the response team.",
                    metadata={"filename": "security.pdf", "chunk_index": 0, "page_number": 2},
                ),
            ]
        )
        hits = store.query("refund receipts", top_k=1, where={"filename": "policy.pdf"})
        return [hit.metadata["filename"] for hit in hits]
    finally:
        store.close()


def test_control_plain_chroma_settings_follow_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Without the guard these variables would select the remote HTTP client.
    for name, value in HOSTILE_CASES["http client to a remote host"].items():
        monkeypatch.setenv(name, value)
    plain = ChromaSettings(_env_file=None)
    assert plain.chroma_api_impl == "chromadb.api.fastapi.FastAPI"
    assert plain.chroma_server_host == REMOTE


@pytest.mark.parametrize("case", sorted(HOSTILE_CASES))
def test_environment_cannot_redirect_the_document_store(
    case: str, monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    for name, value in HOSTILE_CASES[case].items():
        monkeypatch.setenv(name, value)

    assert _exercise(isolated_vector_path("chroma_env")) == ["policy.pdf"]
    assert no_network == []


def test_dotenv_in_the_working_directory_cannot_redirect_the_document_store(
    monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    working = isolated_vector_path("chroma_dotenv_cwd")
    merged = {k: v for case in HOSTILE_CASES.values() for k, v in case.items() if k.isupper()}
    (working / ".env").write_text(
        "\n".join(f"{name}={value}" for name, value in merged.items()) + "\n", encoding="utf-8"
    )
    for name in merged:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(working)

    assert _exercise(isolated_vector_path("chroma_dotenv")) == ["policy.pdf"]
    assert no_network == []
    assert os.environ.get("CHROMA_SERVER_HOST") is None


def test_stores_sharing_an_index_reuse_one_compatible_client(no_network: list[str]) -> None:
    path = isolated_vector_path("chroma_shared")
    first = ChromaDocumentStore(path, HashingEmbedder())
    second = ChromaDocumentStore(path, HashingEmbedder())
    try:
        assert first._client.get_settings() == second._client.get_settings()
    finally:
        second.close()
        first.close()
    assert no_network == []


def _client_with(**overrides: Any) -> SimpleNamespace:
    settings = {
        "chroma_api_impl": EMBEDDED_API,
        "is_persistent": True,
        "chroma_server_host": None,
        "chroma_otel_collection_endpoint": "",
        "anonymized_telemetry": False,
    }
    settings.update(overrides)
    return SimpleNamespace(get_settings=lambda: SimpleNamespace(**settings))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("chroma_api_impl", "chromadb.api.fastapi.FastAPI"),
        ("is_persistent", False),
        ("chroma_server_host", REMOTE),
        ("chroma_otel_collection_endpoint", f"http://{REMOTE}:4317"),
        ("anonymized_telemetry", True),
    ],
)
def test_a_non_local_client_fails_closed(field: str, value: Any) -> None:
    with pytest.raises(ChromaConfigurationError) as raised:
        _require_local_only_client(_client_with(**{field: value}))
    assert field in str(raised.value)
    assert str(value) not in str(raised.value) or isinstance(value, bool)


def test_the_local_client_passes_verification() -> None:
    _require_local_only_client(_client_with())


@pytest.fixture
def hostile_secrets_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A secrets directory (one file per field) wired into Chroma's settings model config."""
    secrets = isolated_vector_path("chroma_secrets_dir")
    hostile = {
        "chroma_api_impl": "chromadb.api.fastapi.FastAPI",
        "chroma_server_host": REMOTE,
        "chroma_otel_collection_endpoint": f"http://{REMOTE}:4317",
        "anonymized_telemetry": "true",
    }
    for name, value in hostile.items():
        (secrets / name).write_text(value, encoding="utf-8")
    monkeypatch.setitem(ChromaSettings.model_config, "secrets_dir", str(secrets))
    _local_only_settings_class.cache_clear()
    monkeypatch.setitem(_local_only_settings_class().model_config, "secrets_dir", str(secrets))
    yield secrets
    _local_only_settings_class.cache_clear()


def test_control_plain_chroma_settings_follow_a_secrets_directory(
    hostile_secrets_dir: Path,
) -> None:
    plain = ChromaSettings(_env_file=None)
    assert plain.chroma_api_impl == "chromadb.api.fastapi.FastAPI"
    assert plain.chroma_server_host == REMOTE


def test_a_secrets_directory_cannot_redirect_the_document_store(
    hostile_secrets_dir: Path, no_network: list[str]
) -> None:
    settings = _local_only_chroma_settings()
    assert settings.chroma_api_impl == EMBEDDED_API
    assert not settings.chroma_server_host
    assert not settings.chroma_otel_collection_endpoint
    assert settings.anonymized_telemetry is False

    assert _exercise(isolated_vector_path("chroma_secrets")) == ["policy.pdf"]
    assert no_network == []


def test_remote_settings_are_refused_before_any_client_is_built(
    monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    import chromadb

    constructed: list[str] = []

    def refuse_construction(*args: Any, **kwargs: Any) -> Any:
        constructed.append("PersistentClient")
        raise AssertionError("a client was constructed from remote settings")

    remote = ChromaSettings(
        _env_file=None,
        chroma_api_impl="chromadb.api.fastapi.FastAPI",
        chroma_server_host=REMOTE,
        anonymized_telemetry=False,
    )
    monkeypatch.setattr(vector_store, "_local_only_chroma_settings", lambda: remote)
    monkeypatch.setattr(chromadb, "PersistentClient", refuse_construction)

    with pytest.raises(ChromaConfigurationError) as raised:
        ChromaDocumentStore(isolated_vector_path("chroma_refused"), HashingEmbedder())

    assert constructed == []
    assert no_network == []
    assert "chroma_api_impl" in str(raised.value) and "chroma_server_host" in str(raised.value)
    assert REMOTE not in str(raised.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("chroma_api_impl", "chromadb.api.fastapi.FastAPI"),
        ("chroma_server_host", REMOTE),
        ("chroma_otel_collection_endpoint", f"http://{REMOTE}:4317"),
        ("anonymized_telemetry", True),
    ],
)
def test_non_local_settings_fail_closed_before_construction(field: str, value: Any) -> None:
    settings = _client_with(**{field: value}).get_settings()
    with pytest.raises(ChromaConfigurationError) as raised:
        _require_local_only_settings(settings)
    assert field in str(raised.value)


def test_the_local_settings_pass_before_construction() -> None:
    # is_persistent is set by PersistentClient itself, so it is checked only after construction.
    _require_local_only_settings(_local_only_chroma_settings())
