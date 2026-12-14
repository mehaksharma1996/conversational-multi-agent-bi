"""Server-side MCP configuration.

Everything that selects *what* the server can see (database, table, document index, tenant) comes
from here, at process start. No tool argument can override any of it, so a host - or a prompt
injected into a host - cannot widen the data scope or pick another tenant.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from config.settings import Settings, get_settings
from src.documents.vector_store import DEFAULT_COLLECTION_NAME
from src.storage.sqlite_store import DEFAULT_TABLE_NAME, validate_identifier
from src.utils.identity import LOCAL_DEV_TENANT_ID, derive_tenant_id

MAX_ROW_LIMIT = 1_000
MAX_TIMEOUT_SECONDS = 30.0
_WORKSPACE_ID = re.compile(r"ws_[a-f0-9]{32}")


class McpConfigurationError(ValueError):
    """Raised at startup for missing or unsafe server configuration (fail closed)."""


@dataclass(frozen=True)
class McpConfig:
    settings: Settings
    database_path: Path
    table_name: str
    tenant_id: str
    max_rows: int
    query_timeout_seconds: float
    vectorstore_dir: Path | None
    collection_name: str
    audit_dir: Path
    # SEC-2 S2: the sqlite backend's index file and the scope it must record. MCP opens it
    # read-only; the scope binds it to this server's tenant, so another tenant's file fails closed.
    document_index_path: Path | None = None
    document_index_scope: str | None = None


def load_mcp_config(
    environ: Mapping[str, str] | None = None,
    settings: Settings | None = None,
) -> McpConfig:
    env = os.environ if environ is None else environ
    active_settings = settings or get_settings()

    raw_database = env.get("MCP_DATABASE_PATH", "").strip()
    if not raw_database:
        raise McpConfigurationError("MCP_DATABASE_PATH is required.")
    database_path = Path(raw_database).expanduser().resolve()
    if not database_path.is_file():
        raise McpConfigurationError("MCP_DATABASE_PATH must point to an existing SQLite file.")

    try:
        table_name = validate_identifier(env.get("MCP_TABLE_NAME", DEFAULT_TABLE_NAME).strip())
    except ValueError as exc:
        raise McpConfigurationError("MCP_TABLE_NAME is not a valid identifier.") from exc

    subject = env.get("MCP_TENANT_SUBJECT", "").strip()
    tenant_id = derive_tenant_id(subject) if subject else LOCAL_DEV_TENANT_ID

    max_rows = _bounded_int(env, "MCP_MAX_ROWS", default=200, low=1, high=MAX_ROW_LIMIT)
    timeout = _bounded_float(
        env, "MCP_QUERY_TIMEOUT_SECONDS", default=5.0, high=MAX_TIMEOUT_SECONDS
    )

    raw_vectorstore = env.get("MCP_VECTORSTORE_DIR", "").strip()
    raw_index = env.get("MCP_DOCUMENT_INDEX_PATH", "").strip()
    raw_workspace = env.get("MCP_DOCUMENT_INDEX_WORKSPACE", "").strip()
    vectorstore_dir: Path | None = None
    document_index_path: Path | None = None
    document_index_scope: str | None = None
    if active_settings.document_index_backend == "sqlite":
        if raw_vectorstore:
            raise McpConfigurationError(
                "MCP_VECTORSTORE_DIR names a Chroma directory, which DOCUMENT_INDEX_BACKEND=sqlite "
                "cannot open; set MCP_DOCUMENT_INDEX_PATH to the document index file instead."
            )
        if raw_index:
            document_index_path = Path(raw_index).expanduser().resolve()
            if not document_index_path.is_file():
                raise McpConfigurationError(
                    "MCP_DOCUMENT_INDEX_PATH must point to an existing document index file."
                )
            if _WORKSPACE_ID.fullmatch(raw_workspace) is None:
                raise McpConfigurationError(
                    "MCP_DOCUMENT_INDEX_WORKSPACE must name the workspace the index belongs to."
                )
            document_index_scope = f"{tenant_id}/{raw_workspace}"
        elif raw_workspace:
            raise McpConfigurationError(
                "MCP_DOCUMENT_INDEX_WORKSPACE requires MCP_DOCUMENT_INDEX_PATH."
            )
    else:
        if raw_index or raw_workspace:
            raise McpConfigurationError(
                "MCP_DOCUMENT_INDEX_PATH and MCP_DOCUMENT_INDEX_WORKSPACE require "
                "DOCUMENT_INDEX_BACKEND=sqlite; the chroma backend uses MCP_VECTORSTORE_DIR."
            )
        vectorstore_dir = Path(raw_vectorstore).expanduser().resolve() if raw_vectorstore else None
        if vectorstore_dir is not None and not vectorstore_dir.is_dir():
            raise McpConfigurationError("MCP_VECTORSTORE_DIR must be an existing directory.")

    # A separate directory from the API's audit files: the hash-chained JSONL sink assumes a
    # single writer per file, and the API may be running at the same time.
    return McpConfig(
        settings=active_settings,
        database_path=database_path,
        table_name=table_name,
        tenant_id=tenant_id,
        max_rows=max_rows,
        query_timeout_seconds=timeout,
        vectorstore_dir=vectorstore_dir,
        collection_name=env.get("MCP_COLLECTION_NAME", DEFAULT_COLLECTION_NAME).strip()
        or DEFAULT_COLLECTION_NAME,
        audit_dir=active_settings.audit_dir / "mcp",
        document_index_path=document_index_path,
        document_index_scope=document_index_scope,
    )


def _bounded_int(env: Mapping[str, str], name: str, *, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError as exc:
        raise McpConfigurationError(f"{name} must be an integer.") from exc
    if not low <= value <= high:
        raise McpConfigurationError(f"{name} must be between {low} and {high}.")
    return value


def _bounded_float(env: Mapping[str, str], name: str, *, default: float, high: float) -> float:
    raw = env.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError as exc:
        raise McpConfigurationError(f"{name} must be a number.") from exc
    if not 0 < value <= high:
        raise McpConfigurationError(f"{name} must be greater than 0 and at most {high:g}.")
    return value
