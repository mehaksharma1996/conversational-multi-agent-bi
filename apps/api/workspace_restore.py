"""Durable publication markers shared by workspace restore and API startup."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from typing import Any


def installing_marker(root: Path) -> Path:
    return root.with_name(f".{root.name}.restore-installing")


def pending_marker(root: Path) -> Path:
    return root.with_name(f".{root.name}.restore-pending")


def marker_exists(path: Path) -> bool:
    """The entry itself marks a restore, even if its contents cannot be read."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def sync_directory(path: Path) -> None:
    if sys.platform != "win32":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish_path(source: Path, target: Path, *, replace: bool = True) -> None:
    """Durably rename entries on the same filesystem."""
    if sys.platform == "win32":
        # MOVEFILE_WRITE_THROUGH and optionally MOVEFILE_REPLACE_EXISTING.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        move = kernel.MoveFileExW
        move.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32)
        move.restype = ctypes.c_int
        if not move(str(source), str(target), 0x9 if replace else 0x8):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        if replace:
            os.replace(source, target)
        else:
            os.link(source, target)
            source.unlink()
        sync_directory(target.parent)
        if source.parent != target.parent:
            sync_directory(source.parent)


def storage_lock_path(root: Path) -> Path:
    """Beside the storage root, so it survives the directory swap that a restore performs."""
    return root.with_name(f".{root.name}.lock")


class StorageLockHeld(RuntimeError):
    """Another process (the API or a restore) holds the storage root."""


class StorageLock:
    """Exclusive, non-blocking OS lock on the storage root for the holder's lifetime.

    The API holds it from the start of startup until shutdown, and a restore holds it from before
    it inspects the root until it has published the pending marker. Neither proceeds while the
    other holds it, so there is no check-then-act window. The operating system releases the lock
    when the holding process exits for any reason, so a crash never leaves a stale lock; an
    interrupted restore is still caught by its installing marker. The lock is advisory and needs a
    local filesystem shared by one kernel (a Docker named volume qualifies; a network share may
    not), and every writer of the root must take it.
    """

    def __init__(self, root: Path) -> None:
        path = storage_lock_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise StorageLockHeld(
                "The workspace storage root is in use by the API or a restore; stop it first."
            ) from exc
        self._handle: Any = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> StorageLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def clear_pending_restore(root: Path) -> None:
    """Clear the marker after the database has durably reconciled the restored state."""
    pending_marker(root).unlink()
    sync_directory(root.parent)
