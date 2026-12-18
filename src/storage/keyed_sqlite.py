"""Keyed-only SQLCipher connections for stores that must never hold plaintext (ADR 0024 D9).

``src.storage.encrypted_sqlite.connect`` deliberately returns plain SQLite when no key is
configured; workspace content written before a key existed depends on that. A store whose payloads
must never be plaintext at rest (durable investigation checkpoints, #149) cannot take that path.
``connect_keyed`` is its only way in:

- a missing or malformed key is refused before the filesystem is touched;
- an absent file is created only when ``create`` is true, so a read never leaves an empty store;
- the file is opened only through the SQLCipher driver, and the connection must prove it is that
  driver (``PRAGMA cipher_version``); there is no stdlib fallback;
- the key must open the file before the connection is returned: a schema read runs first, so a
  wrong or changed key, a plaintext file, or a corrupt first page fails here and not at a later
  write;
- nothing is converted, rekeyed, replaced, or deleted: on failure the file is left as it was.

Failures raise ``KeyedStoreError`` carrying a fixed code only, never a path, key, or driver text.
This module adds no store and changes no existing caller; ADR 0025 (Proposed) decides where it is
used.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from src.storage.encrypted_sqlite import ENCRYPTION_KEY_BYTES

KeyedStoreErrorCode = Literal[
    "key_missing",
    "key_invalid",
    "store_missing",
    "driver_unavailable",
    "driver_not_sqlcipher",
    "store_unreadable",
]


class KeyedStoreError(RuntimeError):
    """A keyed store could not be opened safely. The message is the code alone."""

    def __init__(self, code: KeyedStoreErrorCode) -> None:
        super().__init__(code)
        self.code: KeyedStoreErrorCode = code


def _driver() -> Any:
    try:
        from sqlcipher3 import dbapi2
    except ImportError:
        raise KeyedStoreError("driver_unavailable") from None
    return dbapi2


def connect_keyed(database: Path, *, encryption_key: bytes | None, create: bool) -> Any:
    """Open ``database`` through SQLCipher with ``encryption_key``, or raise ``KeyedStoreError``.

    The returned connection has already proved that the key opens the file. The caller owns it
    and must close it.
    """
    if encryption_key is None:
        raise KeyedStoreError("key_missing")
    if type(encryption_key) is not bytes or len(encryption_key) != ENCRYPTION_KEY_BYTES:
        raise KeyedStoreError("key_invalid")
    path = Path(database)
    if not create and not path.is_file():
        raise KeyedStoreError("store_missing")
    driver = _driver()
    errors: tuple[type[BaseException], ...] = (sqlite3.Error, getattr(driver, "Error", Exception))
    try:
        connection = driver.connect(str(path))
    except errors:
        raise KeyedStoreError("store_unreadable") from None
    try:
        # The key is the first statement, as SQLCipher requires. A driver that is not SQLCipher
        # ignores it silently, so the version check that follows is what refuses that driver.
        connection.execute(f"PRAGMA key = \"x'{encryption_key.hex()}'\"")
        version = connection.execute("PRAGMA cipher_version").fetchone()
        if not version or not version[0]:
            raise KeyedStoreError("driver_not_sqlcipher")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except KeyedStoreError:
        connection.close()
        raise
    except errors:
        connection.close()
        raise KeyedStoreError("store_unreadable") from None
    return connection


__all__ = ["KeyedStoreError", "KeyedStoreErrorCode", "connect_keyed"]
