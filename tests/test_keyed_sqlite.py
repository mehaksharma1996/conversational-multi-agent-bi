"""Keyed-only SQLCipher connections never fall back to plaintext (ADR 0024 D9, #149 groundwork).

Disposable keys and temporary files only; no real store, key, or tenant data is used.
"""

from __future__ import annotations

import sqlite3
import sys
import types
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from src.storage import keyed_sqlite
from src.storage.encrypted_sqlite import connect
from src.storage.keyed_sqlite import KeyedStoreError, connect_keyed

KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
CANARY = "checkpoint-canary-7f3a"
PLAIN_HEADER = b"SQLite format 3\x00"


def _keyed_store(path: Path, key: bytes = KEY) -> Path:
    with closing(connect_keyed(path, encryption_key=key, create=True)) as connection:
        connection.execute("CREATE TABLE payloads (body TEXT NOT NULL)")
        connection.execute("INSERT INTO payloads (body) VALUES (?)", (CANARY,))
        connection.commit()
    return path


def _plain_store(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE payloads (body TEXT NOT NULL)")
        connection.execute("INSERT INTO payloads (body) VALUES (?)", (CANARY,))
        connection.commit()
    return path


def _refused(code: str, **kwargs: Any) -> KeyedStoreError:
    with pytest.raises(KeyedStoreError) as raised:
        connect_keyed(**kwargs)
    assert raised.value.code == code and str(raised.value) == code
    assert raised.value.__cause__ is None  # no driver text travels with the code
    return raised.value


@pytest.mark.parametrize(
    ("key", "code"),
    [
        (None, "key_missing"),
        (b"", "key_invalid"),
        (bytes(31), "key_invalid"),
        (bytes(33), "key_invalid"),
        (bytearray(32), "key_invalid"),
        ("00" * 32, "key_invalid"),
    ],
)
def test_a_missing_or_malformed_key_is_refused_before_any_file_exists(
    tmp_path: Path, key: Any, code: str
) -> None:
    target = tmp_path / "store.db"
    _refused(code, database=target, encryption_key=key, create=True)
    assert not target.exists()


def test_a_read_never_creates_a_store(tmp_path: Path) -> None:
    target = tmp_path / "store.db"
    _refused("store_missing", database=target, encryption_key=KEY, create=False)
    assert not target.exists()


def test_a_keyed_store_round_trips_and_holds_only_ciphertext_at_rest(tmp_path: Path) -> None:
    target = _keyed_store(tmp_path / "store.db")
    with closing(connect_keyed(target, encryption_key=KEY, create=False)) as connection:
        assert connection.execute("SELECT body FROM payloads").fetchall() == [(CANARY,)]
    raw = target.read_bytes()
    assert not raw.startswith(PLAIN_HEADER)
    assert CANARY.encode() not in raw
    with closing(sqlite3.connect(target)) as plain, pytest.raises(sqlite3.DatabaseError):
        plain.execute("SELECT body FROM payloads").fetchall()
    # The existing unkeyed helper cannot read it either: no silent plaintext path exists.
    with closing(connect(target, encryption_key=None)) as unkeyed:
        with pytest.raises(sqlite3.DatabaseError):
            unkeyed.execute("SELECT body FROM payloads").fetchall()


@pytest.mark.parametrize("create", [False, True])
def test_a_wrong_or_changed_key_fails_closed_and_leaves_the_file_unchanged(
    tmp_path: Path, create: bool
) -> None:
    target = _keyed_store(tmp_path / "store.db")
    before = target.read_bytes()
    _refused("store_unreadable", database=target, encryption_key=OTHER_KEY, create=create)
    assert target.read_bytes() == before


@pytest.mark.parametrize("create", [False, True])
def test_a_plaintext_store_is_never_opened_converted_or_replaced(
    tmp_path: Path, create: bool
) -> None:
    target = _plain_store(tmp_path / "legacy.db")
    before = target.read_bytes()
    _refused("store_unreadable", database=target, encryption_key=KEY, create=create)
    assert target.read_bytes() == before and before.startswith(PLAIN_HEADER)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["legacy.db"]


def test_a_corrupt_first_page_fails_closed(tmp_path: Path) -> None:
    target = _keyed_store(tmp_path / "store.db")
    raw = bytearray(target.read_bytes())
    raw[64] ^= 0xFF  # inside page 1's encrypted body: its HMAC no longer matches
    target.write_bytes(bytes(raw))
    _refused("store_unreadable", database=target, encryption_key=KEY, create=False)


def test_a_missing_driver_fails_closed_without_a_plaintext_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_plaintext(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the stdlib driver must never be used")

    monkeypatch.setitem(sys.modules, "sqlcipher3", None)  # ``import`` raises ImportError
    monkeypatch.setattr(sqlite3, "connect", no_plaintext)
    target = tmp_path / "store.db"
    _refused("driver_unavailable", database=target, encryption_key=KEY, create=True)
    assert not target.exists()


def test_a_driver_that_is_not_sqlcipher_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stand-in module that is really the stdlib driver ignores ``PRAGMA key``: refuse it."""
    impostor = types.ModuleType("sqlcipher3")
    impostor.dbapi2 = sqlite3  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlcipher3", impostor)
    target = tmp_path / "store.db"
    _refused("driver_not_sqlcipher", database=target, encryption_key=KEY, create=True)
    # Nothing was written: at most the empty file the driver's open makes, never a payload.
    assert not target.exists() or target.stat().st_size == 0


def test_errors_never_carry_a_path_or_key_material(tmp_path: Path) -> None:
    secret_dir = tmp_path / "tenant_secret_name"
    secret_dir.mkdir()
    target = _keyed_store(secret_dir / "store.db")
    error = _refused("store_unreadable", database=target, encryption_key=OTHER_KEY, create=False)
    text = repr(error) + str(error.args)
    for leaked in ("tenant_secret_name", OTHER_KEY.hex(), KEY.hex(), "not a database"):
        assert leaked not in text


def test_only_the_checkpoint_store_opens_keyed_connections() -> None:
    """ADR 0025 (accepted, D1): the durable checkpoint store is the one production caller."""
    root = Path(__file__).resolve().parents[1]
    users = [
        path.relative_to(root).as_posix()
        for folder in ("apps", "packages", "src", "scripts")
        for path in (root / folder).rglob("*.py")
        if "keyed_sqlite" in path.read_text(encoding="utf-8")
        and path.resolve() != Path(keyed_sqlite.__file__).resolve()
    ]
    assert users == ["apps/api/investigation_checkpoints.py"]
