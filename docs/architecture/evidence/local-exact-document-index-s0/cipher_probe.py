"""SQLCipher plaintext-exposure and failure-mode probe for the S0 contract.

Scratch code, synthetic data only.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import struct
import tempfile
from pathlib import Path

from sqlcipher3 import dbapi2 as sc

KEY = bytes(range(32))
WRONG = bytes(range(1, 33))
MARK = "CANARY-PLAINTEXT-7f3a9c"
VEC = struct.pack("<4f", 0.123456789, -0.987654321, 0.5, 0.25)  # distinctive float32 bytes
results: dict = {}


def keyed(path: Path, key: bytes = KEY):
    c = sc.connect(str(path), isolation_level=None)
    c.execute(f"PRAGMA key = \"x'{key.hex()}'\"")
    return c


def scan(directory: Path) -> dict:
    hits = {}
    for f in sorted(directory.iterdir()):
        if f.is_file():
            data = f.read_bytes()
            hits[f.name] = {
                "bytes": len(data),
                "marker": MARK.encode() in data,
                "vector": VEC in data,
            }
    return hits


def schema(c):
    c.execute(
        "CREATE TABLE IF NOT EXISTS chunks "
        "(position INTEGER PRIMARY KEY, content TEXT, embedding BLOB)"
    )


root = Path(tempfile.mkdtemp(prefix="cipher-probe-"))
try:
    opts = [r[0] for r in sc.connect(":memory:").execute("PRAGMA compile_options")]
    results["cipher_version"] = (
        sc.connect(":memory:").execute("PRAGMA cipher_version").fetchone()[0]
    )
    results["temp_store_compile"] = [o for o in opts if "TEMP_STORE" in o]
    c = sc.connect(":memory:")
    results["temp_store_pragma_default"] = c.execute("PRAGMA temp_store").fetchone()[0]

    # 1. WAL mode, uncommitted-then-committed writes, files scanned while open (before checkpoint)
    d = root / "wal"
    d.mkdir()
    c = keyed(d / "index.sqlite3")
    results["wal_journal_mode"] = c.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    c.execute("PRAGMA wal_autocheckpoint=0")
    schema(c)
    c.execute("BEGIN IMMEDIATE")
    c.executemany(
        "INSERT INTO chunks(content, embedding) VALUES (?, ?)",
        [(f"{MARK} {i}", VEC * 64) for i in range(500)],
    )
    c.execute("COMMIT")
    results["wal_files_open_uncheckpointed"] = scan(d)
    c.close()
    results["wal_files_after_close"] = scan(d)

    # 2. rollback journal (DELETE mode): scan during an open write transaction
    d = root / "journal"
    d.mkdir()
    c = keyed(d / "index.sqlite3")
    c.execute("PRAGMA journal_mode=DELETE")
    schema(c)
    c.executemany(
        "INSERT INTO chunks(content, embedding) VALUES (?, ?)",
        [(f"{MARK} {i}", VEC * 64) for i in range(500)],
    )
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE chunks SET content = content || ' x'")
    results["journal_files_mid_transaction"] = scan(d)
    c.execute("ROLLBACK")
    c.close()

    # 3. temp spill: large ORDER BY with temp_store=FILE forced, then default
    d = root / "temp"
    d.mkdir()
    os.environ["SQLITE_TMPDIR"] = str(d)
    c = keyed(d / "index.sqlite3")
    c.execute("PRAGMA temp_store=FILE")
    c.execute("PRAGMA cache_size=-64")
    schema(c)
    c.executemany(
        "INSERT INTO chunks(content, embedding) VALUES (?, ?)",
        [(f"{MARK} {i}", VEC * 64) for i in range(3000)],
    )
    cur = c.execute("SELECT content FROM chunks ORDER BY content DESC")
    cur.fetchmany(5)
    results["temp_store_file_scan_during_sort"] = scan(d)
    cur.fetchall()
    c.close()

    # 4. backup API: keyed source -> unkeyed destination (plaintext risk) and -> keyed destination
    src = keyed(root / "wal" / "index.sqlite3")
    plain_dest = sc.connect(str(root / "backup-plain.sqlite3"))
    try:
        src.backup(plain_dest)
        plain_dest.close()
        data = (root / "backup-plain.sqlite3").read_bytes()
        results["backup_to_unkeyed_dest"] = {"marker_plaintext": MARK.encode() in data}
    except Exception as exc:  # noqa: BLE001
        results["backup_to_unkeyed_dest"] = {"error": type(exc).__name__, "msg": str(exc)[:120]}
    keyed_dest = keyed(root / "backup-keyed.sqlite3")
    try:
        src.backup(keyed_dest)
        keyed_dest.close()
        data = (root / "backup-keyed.sqlite3").read_bytes()
        results["backup_to_keyed_dest"] = {"marker_plaintext": MARK.encode() in data}
    except Exception as exc:  # noqa: BLE001
        results["backup_to_keyed_dest"] = {"error": type(exc).__name__, "msg": str(exc)[:120]}
    src.close()

    # 5. reopen/restart, wrong key, no key, plain sqlite3 on keyed file,
    #    keyed open of plaintext file
    path = root / "wal" / "index.sqlite3"
    c = keyed(path)
    results["reopen_correct_key_count"] = c.execute("SELECT count(*) FROM chunks").fetchone()[0]
    c.close()

    def attempt(fn):
        try:
            return {"ok": True, "value": fn()}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__, "msg": str(exc)[:80]}

    results["wrong_key"] = attempt(
        lambda: keyed(path, WRONG).execute("SELECT count(*) FROM chunks").fetchone()[0]
    )
    results["sqlcipher_no_key"] = attempt(
        lambda: sc.connect(str(path)).execute("SELECT count(*) FROM chunks").fetchone()[0]
    )
    results["stdlib_sqlite3_on_keyed"] = attempt(
        lambda: sqlite3.connect(str(path)).execute("SELECT count(*) FROM chunks").fetchone()[0]
    )
    plain = root / "plain.sqlite3"
    p = sqlite3.connect(str(plain))
    p.execute("CREATE TABLE t(x)")
    p.execute("INSERT INTO t VALUES (1)")
    p.commit()
    p.close()
    results["keyed_open_of_plaintext_file"] = attempt(
        lambda: keyed(plain).execute("SELECT count(*) FROM t").fetchone()[0]
    )
    # wrong key must not be able to "create" over an existing file: write attempt
    results["wrong_key_write_attempt"] = attempt(
        lambda: keyed(path, WRONG).execute("CREATE TABLE z(x)")
    )
    c = keyed(path)
    results["after_wrong_key_attempts_correct_key_count"] = c.execute(
        "SELECT count(*) FROM chunks"
    ).fetchone()[0]
    c.close()

    # 6. corruption: flip bytes in a data page (page 3) and in the header salt
    corrupt = root / "corrupt.sqlite3"
    shutil.copy(path, corrupt)
    c = keyed(corrupt)
    c.execute("PRAGMA journal_mode=DELETE")
    c.close()
    data = bytearray(corrupt.read_bytes())
    page = 4096
    for i in range(3 * page + 100, 3 * page + 116):
        data[i] ^= 0xFF
    corrupt.write_bytes(bytes(data))
    c = keyed(corrupt)
    results["corrupt_page_full_scan"] = attempt(
        lambda: len(c.execute("SELECT content, embedding FROM chunks").fetchall())
    )
    results["corrupt_page_integrity_check"] = attempt(
        lambda: c.execute("PRAGMA integrity_check").fetchall()[:2]
    )
    results["corrupt_page_cipher_integrity_check"] = attempt(
        lambda: c.execute("PRAGMA cipher_integrity_check").fetchall()[:3]
    )
    c.close()
    trunc = root / "trunc.sqlite3"
    shutil.copy(corrupt, trunc)
    trunc.write_bytes(trunc.read_bytes()[: page * 2 + 17])
    results["truncated_file_open"] = attempt(
        lambda: keyed(trunc).execute("SELECT count(*) FROM chunks").fetchone()[0]
    )
finally:
    shutil.rmtree(root, ignore_errors=True)

print(json.dumps(results, indent=1))
