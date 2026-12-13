"""SQLCipher behaviour of the SQLite document index (contract section 8, SEC-2 S1).

Canary text, canary filenames and distinctive vector bytes are written to a keyed index, then every
file the index produces is scanned for them. Keys are synthetic test bytes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from sqlcipher3 import dbapi2 as sqlcipher

from src.documents import sqlite_index
from src.documents.chunker import DocumentChunk
from src.documents.index_types import DocumentIndexError
from src.documents.sqlite_index import (
    SqliteDocumentStore,
    VectorCache,
    classify_sqlcipher_memory_error,
)
from src.storage import encrypted_sqlite
from tests.document_index_support import LookupEmbedder, open_store

REPO_ROOT = Path(__file__).resolve().parents[1]
KEY = bytes.fromhex("6b" * 32)
OTHER_KEY = bytes.fromhex("17" * 32)
CANARY_TEXT = "ZEBRA-CANARY-TEXT-40417"
CANARY_FILE = "CANARY-FILENAME-88123.pdf"
CANARY_VECTOR = np.array([0.6, 0.8, 0.0, 0.0], dtype=np.float64)  # already unit length


def _canary_bytes() -> list[bytes]:
    vector = CANARY_VECTOR.astype("<f4").tobytes()
    return [CANARY_TEXT.encode(), CANARY_FILE.encode(), vector]


def _keyed_store(path: Path, cache: VectorCache | None = None, key: bytes = KEY):
    embedder = LookupEmbedder({CANARY_TEXT: CANARY_VECTOR, "q": [0.6, 0.8, 0, 0]})
    store = open_store(path, embedder, cache=cache or VectorCache(32), key=key)
    return store, embedder


def _fill(store: SqliteDocumentStore, embedder: LookupEmbedder, rows: int = 1) -> None:
    chunks = [DocumentChunk(id="canary", text=CANARY_TEXT, metadata={"filename": CANARY_FILE})]
    for index in range(1, rows):
        text = f"filler paragraph {index} " * 20
        embedder.vectors[text] = np.random.default_rng(index).standard_normal(4)
        chunks.append(DocumentChunk(id=f"f{index}", text=text, metadata={"filename": "x.pdf"}))
    store.replace_chunks(chunks)


def _scan_directory(directory: Path) -> list[tuple[str, bytes]]:
    found: list[tuple[str, bytes]] = []
    for file in directory.iterdir():
        data = file.read_bytes()
        found.extend((file.name, canary) for canary in _canary_bytes() if canary in data)
    return found


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- no plaintext on disk ----------


def test_keyed_index_files_hold_no_plaintext_while_open_and_after_close(tmp_path: Path) -> None:
    path = tmp_path / "docindex" / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=200)
    assert store.query("q", top_k=1)[0].text == CANARY_TEXT

    assert (path.parent / "index.sqlite3-wal").exists()
    assert _scan_directory(path.parent) == []
    store.close()
    assert _scan_directory(path.parent) == []
    assert path.read_bytes()[:16] != b"SQLite format 3\x00"


def test_unkeyed_control_does_contain_the_canaries(tmp_path: Path) -> None:
    """Positive control: the scan would see the canaries if they were written in plaintext."""
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path, key=None)  # type: ignore[arg-type]
    _fill(store, embedder)
    store.close()

    assert {canary for _, canary in _scan_directory(tmp_path)} == set(_canary_bytes())


def test_keyed_connections_keep_temporary_storage_in_memory(tmp_path: Path) -> None:
    store, embedder = _keyed_store(tmp_path / "index.sqlite3")

    assert store._connection.execute("PRAGMA temp_store").fetchone()[0] == 2
    options = {row[0] for row in store._connection.execute("PRAGMA compile_options")}
    assert "TEMP_STORE=2" in options


_LARGE_REPLACEMENT = r"""
import sys, numpy as np
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from src.documents.chunker import DocumentChunk
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache
from tests.document_index_support import LookupEmbedder
text = sys.argv[3]
embedder = LookupEmbedder()
chunks = []
for i in range(3000):
    body = f"{text} {i} " + "padding " * 60
    embedder.vectors[body] = np.random.default_rng(i).standard_normal(64)
    chunks.append(DocumentChunk(id=f"c{i}", text=body, metadata={"filename": "x.pdf"}))
store = SqliteDocumentStore(Path(sys.argv[2]), embedder, scope="t/w",
    embedding_model="lookup-test-v1", encryption_key=bytes.fromhex("6b" * 32),
    cache=VectorCache(32))
store.replace_chunks(chunks)
store.query(chunks[0].text, top_k=3)
store.close()
"""


def test_large_keyed_replacement_writes_no_plaintext_temporary_files(tmp_path: Path) -> None:
    temp_dir = tmp_path / "sqlite-tmp"
    temp_dir.mkdir()
    env = {
        **os.environ,
        "SQLITE_TMPDIR": str(temp_dir),
        "TMP": str(temp_dir),
        "TEMP": str(temp_dir),
    }
    index = tmp_path / "docindex" / "index.sqlite3"
    subprocess.run(
        [sys.executable, "-c", _LARGE_REPLACEMENT, str(REPO_ROOT), str(index), CANARY_TEXT],
        check=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=180,
        capture_output=True,
    )

    leaked = [
        file.name
        for file in temp_dir.rglob("*")
        if file.is_file() and CANARY_TEXT.encode() in file.read_bytes()
    ]
    assert leaked == []
    assert all(CANARY_TEXT.encode() not in f.read_bytes() for f in index.parent.iterdir())


# --- keys ----------


def test_restart_with_the_same_key_returns_the_same_results(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=20)
    before = store.query("q", top_k=5)
    store.close()

    reopened, _ = _keyed_store(path)
    assert reopened.query("q", top_k=5) == before


@pytest.mark.parametrize("variant", ["wrong_key", "missing_key", "plaintext_under_key"])
def test_key_mismatches_fail_closed_and_leave_the_file_untouched(
    tmp_path: Path, variant: str
) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path, key=None if variant == "plaintext_under_key" else KEY)  # type: ignore[arg-type]
    _fill(store, embedder)
    store.close()
    before = _digest(path)
    open_key = {"wrong_key": OTHER_KEY, "missing_key": None, "plaintext_under_key": KEY}[variant]

    for _ in range(2):
        with pytest.raises(DocumentIndexError) as raised:
            open_store(path, embedder, cache=VectorCache(32), key=open_key)
        assert raised.value.category == "index_key_mismatch"

    assert _digest(path) == before
    assert {file.name for file in tmp_path.iterdir()} == {"index.sqlite3"}


def test_incompatible_sqlcipher_format_fails_closed_as_key_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    with closing(sqlcipher.connect(str(path))) as legacy:
        legacy.execute(f"PRAGMA key = \"x'{KEY.hex()}'\"")
        legacy.execute("PRAGMA cipher_compatibility = 3")
        legacy.execute("CREATE TABLE t (x)")
        legacy.commit()
    before = _digest(path)

    with pytest.raises(DocumentIndexError) as raised:
        open_store(path, LookupEmbedder(), cache=VectorCache(32), key=KEY)

    assert raised.value.category == "index_key_mismatch" and _digest(path) == before


def test_required_key_refuses_construction_and_creates_no_file(tmp_path: Path) -> None:
    path = tmp_path / "docindex" / "index.sqlite3"
    with pytest.raises(DocumentIndexError) as raised:
        SqliteDocumentStore(
            path,
            LookupEmbedder(),
            scope="t/w",
            embedding_model="lookup-test-v1",
            encryption_required=True,
            cache=VectorCache(32),
        )

    assert raised.value.category == "index_key_required"
    assert not path.parent.exists()


def test_backup_restores_with_the_same_key_and_fails_closed_with_another(tmp_path: Path) -> None:
    path = tmp_path / "live" / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=10)
    expected = store.query("q", top_k=3)
    store.close()
    restored = tmp_path / "restored" / "index.sqlite3"
    restored.parent.mkdir()
    restored.write_bytes(path.read_bytes())

    same, _ = _keyed_store(restored)
    assert same.query("q", top_k=3) == expected
    same.close()
    with pytest.raises(DocumentIndexError) as raised:
        _keyed_store(restored, key=OTHER_KEY)
    assert raised.value.category == "index_key_mismatch"


def test_sqlcipher_refuses_a_backup_into_an_unkeyed_database(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder)
    store.close()
    source = encrypted_sqlite.connect(path, encryption_key=KEY)
    target = sqlcipher.connect(str(tmp_path / "plain.sqlite3"))
    try:
        with pytest.raises(sqlcipher.OperationalError):
            source.backup(target)
    finally:
        source.close()
        target.close()
    assert CANARY_TEXT.encode() not in (tmp_path / "plain.sqlite3").read_bytes()


def test_keyed_corruption_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=200)
    store.close()
    original = path.read_bytes()
    outcomes = []
    for offset in (4096 * 3 + 200, len(original) - 100):
        corrupt = bytearray(original)
        corrupt[offset] ^= 0x01
        path.write_bytes(bytes(corrupt))
        with pytest.raises(DocumentIndexError) as raised:
            _keyed_store(path)
        outcomes.append(raised.value.category)
    path.write_bytes(original[: len(original) // 2])
    with pytest.raises(DocumentIndexError) as truncated:
        _keyed_store(path)

    assert outcomes == ["index_unreadable", "index_unreadable"]
    assert truncated.value.category == "index_unreadable"


def test_key_bytes_never_reach_logs_messages_or_repr(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder)
    store.close()
    messages = [repr(store)]
    for key in (OTHER_KEY, None):
        with pytest.raises(DocumentIndexError) as raised:
            open_store(path, embedder, cache=VectorCache(32), key=key)
        messages += [str(raised.value), repr(raised.value), repr(raised.value.__cause__)]

    emitted = " ".join(messages) + caplog.text
    for secret in (KEY.hex(), OTHER_KEY.hex(), KEY.hex().upper()):
        assert secret not in emitted
    assert "index_key_mismatch" in caplog.text


_STDERR_PROBE = r"""
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from src.documents.index_types import DocumentIndexError
from src.documents.sqlite_index import SqliteDocumentStore, VectorCache
from tests.document_index_support import LookupEmbedder
try:
    SqliteDocumentStore(Path(sys.argv[2]), LookupEmbedder(), scope="t/w",
        embedding_model="lookup-test-v1", encryption_key=bytes.fromhex("17" * 32),
        cache=VectorCache(32))
except DocumentIndexError as exc:
    print(exc.category)
"""


def test_sqlcipher_stderr_on_failure_carries_no_content(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=5)
    store.close()

    completed = subprocess.run(
        [sys.executable, "-c", _STDERR_PROBE, str(REPO_ROOT), str(path)],
        capture_output=True,
        cwd=REPO_ROOT,
        timeout=60,
    )

    assert completed.stdout.decode().strip() == "index_key_mismatch"
    stderr = completed.stderr
    for canary in (*_canary_bytes(), KEY.hex().encode(), OTHER_KEY.hex().encode()):
        assert canary not in stderr
        assert canary.decode("latin-1").encode("utf-16-le") not in stderr


# --- MemoryError classification (section 8) ----------


def test_wrong_key_write_memory_error_is_classified_as_key_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=20)
    store.close()
    wrong = encrypted_sqlite.connect(path, encryption_key=OTHER_KEY)
    try:
        # SQLCipher 4.12: the first read fails as "not a database"; the following write raises
        # MemoryError (section 9.5). That MemoryError is what must be classified.
        with pytest.raises(sqlcipher.DatabaseError):
            wrong.execute("SELECT count(*) FROM chunks").fetchall()
        with pytest.raises(MemoryError):
            wrong.execute("INSERT INTO chunks (position) VALUES (99)")
    finally:
        wrong.close()

    assert classify_sqlcipher_memory_error(path, OTHER_KEY) == "index_key_mismatch"
    assert classify_sqlcipher_memory_error(path, KEY) is None


def test_integrity_check_memory_error_on_a_corrupt_keyed_file_is_corruption(
    tmp_path: Path,
) -> None:
    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=200)
    store.close()
    corrupt = bytearray(path.read_bytes())
    corrupt[4096 * 4 + 300] ^= 0x01
    path.write_bytes(bytes(corrupt))
    connection = encrypted_sqlite.connect(path, encryption_key=KEY)
    try:
        with pytest.raises((MemoryError, sqlcipher.DatabaseError)):
            connection.execute("PRAGMA integrity_check").fetchall()
    finally:
        connection.close()

    assert classify_sqlcipher_memory_error(path, KEY) == "index_unreadable"


def test_memory_errors_from_numpy_or_a_healthy_file_are_resource_failures(
    tmp_path: Path, monkeypatch
) -> None:
    import src.documents.sqlite_index as module

    path = tmp_path / "index.sqlite3"
    store, embedder = _keyed_store(path)
    _fill(store, embedder, rows=20)

    def numpy_exhausted(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(module, "score_rows", numpy_exhausted)
    with pytest.raises(DocumentIndexError) as from_numpy:
        store.query("q", top_k=1)
    monkeypatch.undo()

    real_read_meta = store._read_meta
    calls = {"n": 0}

    def sqlcipher_exhausted(connection):
        calls["n"] += 1
        if calls["n"] == 1:
            raise MemoryError  # as if raised by a SQLCipher statement on this healthy file
        return real_read_meta(connection)

    monkeypatch.setattr(store, "_read_meta", sqlcipher_exhausted)
    with pytest.raises(MemoryError) as from_sqlcipher:
        store.count()
    monkeypatch.undo()

    assert from_numpy.value.category == "index_resource_exhausted"
    assert not isinstance(from_sqlcipher.value, DocumentIndexError)
    assert store.count() == 20  # never marked unreadable


# --- AI review follow-ups (S1): the MemoryError probe ----------


@pytest.mark.parametrize("streaming", [False, True], ids=["cached", "streamed"])
def test_a_numpy_memory_error_inside_a_keyed_scan_never_reaches_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    cache = VectorCache(32)
    store, embedder = _keyed_store(tmp_path / "index.sqlite3", cache)
    _fill(store, embedder, rows=3)
    blocker = cache.reserve("/blocker", cache.ceiling_bytes) if streaming else None
    probes: list[object] = []

    def probe(*args: object, **kwargs: object) -> str:
        probes.append(args)
        return "index_unreadable"

    def out_of_memory(*_: object) -> None:
        raise MemoryError

    monkeypatch.setattr(sqlite_index, "classify_sqlcipher_memory_error", probe)
    monkeypatch.setattr(sqlite_index, "_digest_row", out_of_memory)  # NumPy-side work in a scan

    with pytest.raises(DocumentIndexError) as caught:
        store.query("q", top_k=1)
    assert caught.value.category == "index_resource_exhausted"
    assert probes == []
    if blocker is not None:
        cache.cancel(blocker)
    assert cache.bytes_in_use == 0


def _sqlite_error(code: int) -> sqlcipher.OperationalError:
    error = sqlcipher.OperationalError("synthetic")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize(
    "failure",
    [MemoryError(), _sqlite_error(5), _sqlite_error(10), OSError("synthetic")],
    ids=["probe-oom", "busy", "ioerr", "oserror"],
)
def test_the_probe_cannot_decide_on_its_own_resource_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    path = tmp_path / "index.sqlite3"
    _keyed_store(path)[0].close()

    def fail(*_: object, **__: object) -> None:
        raise failure

    monkeypatch.setattr(sqlite_index.encrypted_sqlite, "connect", fail)
    assert classify_sqlcipher_memory_error(path, KEY) is None


@pytest.mark.parametrize("read_only", [False, True], ids=["read-write", "read-only"])
def test_the_probe_never_creates_a_missing_file(tmp_path: Path, read_only: bool) -> None:
    missing = tmp_path / "absent.sqlite3"
    assert classify_sqlcipher_memory_error(missing, KEY, read_only=read_only) == "index_unreadable"
    assert not missing.exists()


def test_a_read_only_probe_leaves_the_files_untouched(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite3"
    _keyed_store(path)[0].close()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    assert classify_sqlcipher_memory_error(path, KEY, read_only=True) is None
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
