# ruff: noqa
# Verbatim record of a SEC-2 S3 P13 diagnostic experiment (2026-12-14), kept as run. Not a test,
# not a gate; see ../array-interface-2026-12-14.md for how it was invoked and what it showed.
"""Isolated experiment: does a SQLCipher writer on file X stall small SQLCipher reads on file Y?"""

import os, sqlite3, statistics, sys, threading, time
from pathlib import Path
from sqlcipher3 import dbapi2 as sc

D = Path(sys.argv[1])
KEY = "x'" + bytes(range(32)).hex() + "'"


def keyed(path):
    c = sc.connect(str(path), check_same_thread=False)
    c.execute(f'PRAGMA key = "{KEY}"')
    return c


def setup_reader(path):
    c = keyed(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE IF NOT EXISTS m(k TEXT PRIMARY KEY, v TEXT)")
    c.executemany("INSERT OR REPLACE INTO m VALUES (?,?)", [(f"k{i}", "v" * 40) for i in range(20)])
    c.commit()
    return c


def writer_loop(kind, path, stop):
    c = keyed(path) if kind != "plain" else sqlite3.connect(str(path), check_same_thread=False)
    if kind == "keyed-memsec":
        c.execute("PRAGMA cipher_memory_security = ON")
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE IF NOT EXISTS t(p INTEGER, e BLOB)")
    blob = os.urandom(4096)
    while not stop.is_set():
        c.execute("BEGIN")
        c.execute("DELETE FROM t")
        c.executemany("INSERT INTO t VALUES (?,?)", [(i, blob) for i in range(5000)])
        c.commit()
        time.sleep(0.2)
    c.close()


def run(kind, seconds=6.0):
    for f in D.glob(f"{kind}*"):
        f.unlink()
    r = setup_reader(D / f"{kind}-y.db")
    stop = threading.Event()
    lat = []
    w = (
        threading.Thread(target=writer_loop, args=(kind, D / f"{kind}-x.db", stop))
        if kind != "none"
        else None
    )
    if w:
        w.start()
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        t = time.perf_counter()
        r.execute("BEGIN")
        r.execute("SELECT v FROM m WHERE k='k3'").fetchone()
        r.execute("COMMIT")
        lat.append((time.perf_counter() - t) * 1000)
        time.sleep(0.002)
    stop.set()
    w and w.join()
    r.close()
    lat.sort()
    p = lambda q: round(lat[min(len(lat) - 1, int(q * (len(lat) - 1)))], 3)
    print(
        f"{kind:13s} n={len(lat)} p50={p(0.5)} p95={p(0.95)} p99={p(0.99)} max={round(lat[-1], 1)} over25={sum(x > 25 for x in lat)}"
    )


c = keyed(D / "probe.db")
print(
    "cipher_version",
    c.execute("PRAGMA cipher_version").fetchone(),
    "memory_security",
    c.execute("PRAGMA cipher_memory_security").fetchone(),
    "provider",
    c.execute("PRAGMA cipher_provider").fetchone(),
)
c.close()
for kind in sys.argv[2].split(","):
    run(kind)
