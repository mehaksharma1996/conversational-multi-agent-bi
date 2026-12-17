"""SEC-2 S2 interpretation 5. Exercise actual read-only opens against interrupted writers."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from apps.mcp import server
from apps.mcp.config import McpConfig, load_mcp_config
from packages.governance import InMemoryAuditSink
from src.documents.index_types import DocumentIndexError
from src.documents.retriever import DocumentRetriever
from src.documents.sqlite_index import SqliteDocumentStore
from src.storage import encrypted_sqlite
from src.utils.identity import LOCAL_DEV_TENANT_ID
from tests.document_index_support import LookupEmbedder
from tests.test_document_index_callers import (
    KEY,
    WORKSPACE,
    _mcp_root,
    _sqlite_settings,
    _write_index,
)

pytestmark = pytest.mark.parametrize("key", [None, KEY], ids=["sqlite", "sqlcipher"])


def _fixture(key: bytes | None, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, McpConfig]:
    root, database = _mcp_root("mcp_journal", key)
    settings = _sqlite_settings(root, key)
    path = _write_index(root / "source", f"{LOCAL_DEV_TENANT_ID}/{WORKSPACE}", key, settings)
    monkeypatch.setattr(
        server, "SentenceTransformerEmbedder", lambda _: LookupEmbedder({"where": [1, 0, 0]})
    )
    monkeypatch.setattr(server, "JsonlAuditSink", lambda _: InMemoryAuditSink())
    return path, load_mcp_config(
        {
            "MCP_DATABASE_PATH": str(database),
            "MCP_DOCUMENT_INDEX_PATH": str(path),
            "MCP_DOCUMENT_INDEX_WORKSPACE": WORKSPACE,
        },
        settings,
    )


def _durable_files(path: Path) -> dict[str, tuple[int, int, str]]:
    # SQLite's coordination file is volatile. Check it separately from the recovery inputs.
    return {
        file.name: (
            file.stat().st_ino,
            file.stat().st_mtime_ns,
            hashlib.sha256(file.read_bytes()).hexdigest(),
        )
        for file in path.parent.iterdir()
        if not file.name.endswith("-shm")
    }


def _read(config: McpConfig) -> None:
    core = server.build_core_from_config(config)
    assert isinstance(core._retriever, DocumentRetriever)
    store = core._retriever.store
    assert isinstance(store, SqliteDocumentStore)
    try:
        assert [p.text for p in core.search_documents("where", top_k=2).passages] == ["c0", "c1"]
        with pytest.raises(PermissionError):
            store.reset()
    finally:
        store.close()


# Use an isolated child so SQLite cannot roll the write back on normal interpreter shutdown.
# The only key is the synthetic test vector. Spilling forces actual on-disk recovery inputs.
_WRITER = """
import os, sys
path, keyed, mode, digest = sys.argv[1:]
if keyed == 'yes':
    from sqlcipher3 import dbapi2 as driver
else:
    import sqlite3 as driver
db = driver.connect(path, isolation_level=None)
if keyed == 'yes':
    db.execute("PRAGMA key = \\"x'" + '6b' * 32 + "'\\"")
assert db.execute('PRAGMA journal_mode=' + mode).fetchone()[0] == mode
db.execute('PRAGMA synchronous=FULL')
db.execute('PRAGMA cache_size=3')
db.execute('PRAGMA cache_spill=ON')
if mode == 'wal':
    db.execute('PRAGMA wal_autocheckpoint=0')
    # Main alone has a stale digest. Only the committed WAL repair yields valid evidence.
    db.execute("UPDATE chunks SET content='stale'")
    assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
    db.execute("UPDATE chunks SET content=? || position", ('c' if digest == 'valid' else 'bad',))
    committed = os.path.getsize(path + '-wal')
    assert committed > 32
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE chunks SET content='uncommitted'")
db.execute("CREATE TABLE spill (payload BLOB)")
db.execute("INSERT INTO spill VALUES (zeroblob(524288))")
assert db.in_transaction
if mode == 'wal':
    assert os.path.getsize(path + '-wal') > committed
else:
    assert os.path.getsize(path + '-journal') > 512
os._exit(0)
"""


def _interrupt(path: Path, key: bytes | None, mode: str, digest: str = "valid") -> None:
    subprocess.run(
        [sys.executable, "-I", "-c", _WRITER, str(path), "yes" if key else "no", mode, digest],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("digest", ["valid", "invalid"])
def test_crash_wal_without_shared_memory(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch, digest: str
) -> None:
    path, config = _fixture(key, monkeypatch)
    _interrupt(path, key, "wal", digest)
    # Copy the two durable inputs to a new directory. Never remove a writer's files.
    image = path.parent.parent / "image" / path.name
    image.parent.mkdir()
    for suffix in ("", "-wal"):
        shutil.copyfile(str(path) + suffix, str(image) + suffix)
    config = replace(config, document_index_path=image)
    shm = Path(str(image) + "-shm")
    assert not shm.exists()
    before = _durable_files(image)
    if digest == "valid":
        _read(config)
    else:
        with pytest.raises(DocumentIndexError) as refused:
            server.build_core_from_config(config)
        assert refused.value.category == "index_unreadable"
    assert _durable_files(image) == before
    assert shm.is_file() and shm.stat().st_size > 0


def test_hot_rollback_journal_is_refused_and_preserved(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, config = _fixture(key, monkeypatch)
    _interrupt(path, key, "delete")
    journal = Path(str(path) + "-journal")
    assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")
    before = _durable_files(path)
    with pytest.raises(DocumentIndexError) as refused:
        server.build_core_from_config(config)
    assert refused.value.category == "index_unreadable"
    assert _durable_files(path) == before


def test_reader_during_live_wal_write(key: bytes | None, monkeypatch: pytest.MonkeyPatch) -> None:
    path, config = _fixture(key, monkeypatch)
    with closing(encrypted_sqlite.connect(path, encryption_key=key)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        writer.execute("PRAGMA cache_size=3")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE chunks SET content='uncommitted'")
        writer.execute("CREATE TABLE spill (payload BLOB)")
        writer.execute("INSERT INTO spill VALUES (zeroblob(524288))")
        assert Path(str(path) + "-wal").stat().st_size > 32
        before = _durable_files(path)
        _read(config)
        assert writer.in_transaction
        assert _durable_files(path) == before
        writer.rollback()
    _read(config)


def test_read_only_open_of_clean_checkpoint(
    key: bytes | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, config = _fixture(key, monkeypatch)
    assert {file.name for file in path.parent.iterdir()} == {path.name}
    before = _durable_files(path)
    _read(config)
    after = _durable_files(path)
    assert after[path.name] == before[path.name]
    assert set(after) <= {path.name, path.name + "-wal"}
    wal = Path(str(path) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
