# ruff: noqa
# Verbatim record of a SEC-2 S3 P13 diagnostic experiment (2026-12-14), kept as run. Not a test,
# not a gate; see ../array-interface-2026-12-14.md for how it was invoked and what it showed.
import threading, time, numpy as np

rng = np.random.default_rng(0)
f32 = rng.standard_normal((5000, 1024)).astype(np.float32)
blocks = [f32[i : i + 64].copy() for i in range(0, 5000, 64)]
late = []
stop = threading.Event()


def probe():
    while not stop.is_set():
        t = time.perf_counter()
        time.sleep(0.001)
        late.append((time.perf_counter() - t) * 1000 - 1)


th = threading.Thread(target=probe)
th.start()
time.sleep(0.2)


def measure(name, fn, reps=5):
    worst = 0.0
    dur = []
    for _ in range(reps):
        late.clear()
        time.sleep(0.05)
        t = time.perf_counter()
        fn()
        dur.append((time.perf_counter() - t) * 1000)
        time.sleep(0.01)
        worst = max(worst, max(late))
    print(f"{name:34s} op_ms={round(min(dur), 1):7} worst_probe_lateness_ms={round(worst, 1)}")


m64 = f32.astype(np.float64)
measure("concatenate 79 float32 blocks", lambda: np.concatenate(blocks))
measure("asarray float32->float64", lambda: np.asarray(f32, dtype=np.float64))
measure("isfinite(m).all()", lambda: np.isfinite(m64).all())
measure("einsum ij,ij->i", lambda: np.einsum("ij,ij->i", m64, m64))
norms = np.sqrt(np.einsum("ij,ij->i", m64, m64))
safe = np.where(norms > 0, norms, 1.0)
measure("m / safe[:, None]", lambda: m64 / safe[:, None])
q = m64 / safe[:, None]
measure("astype('<f4')", lambda: q.astype("<f4"))
measure("ascontiguousarray(astype)", lambda: np.ascontiguousarray(q.astype("<f4")))
rows = np.ascontiguousarray(q.astype("<f4"))
measure("5000 x row.tobytes()", lambda: [r.tobytes() for r in rows])
measure("list->float64 (old path)", lambda: np.asarray(f32.tolist(), dtype=np.float64), reps=2)
stop.set()
th.join()
