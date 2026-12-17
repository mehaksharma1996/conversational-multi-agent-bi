"""Durable publication markers shared by workspace restore and API startup."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path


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


def clear_pending_restore(root: Path) -> None:
    """Clear the marker after the database has durably reconciled the restored state."""
    pending_marker(root).unlink()
    sync_directory(root.parent)
