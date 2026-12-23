"""Linux and macOS hooks."""
from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, TextIO

from towerpilot.platforms.base import Platform


def _open_folder(folder: Path) -> int:
    """A descriptor for `folder` (an absolute path without links), opened one level at a time without following a link:
    a level swapped for a link fails the open, and later work through the descriptor cannot be redirected."""
    # O_PATH (Linux) also passes a folder this user may enter but not list
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", 0)
    fd = os.open(folder.anchor, flags)
    for part in folder.parts[1:]:
        try:
            deeper = os.open(part, flags, dir_fd=fd)
        finally:
            os.close(fd)
        fd = deeper
    return fd


class PosixPlatform(Platform):
    adb_name = "adb"

    def hidden_process_kwargs(self, *, responsive: bool = False) -> dict[str, Any]:
        return {}  # no console windows here, and raising a priority needs root

    def detached_process_kwargs(self) -> dict[str, Any]:
        return {"start_new_session": True}

    def try_lock(self, handle: TextIO) -> bool:
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EACCES):
                return False
            raise
        return True

    def write_new_inside(self, path: Path, data: bytes, anchor: Path) -> bool:
        parent = path.parent.resolve()
        if not parent.is_relative_to(anchor):
            return False
        folder = _open_folder(parent)
        try:
            fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        finally:
            os.close(folder)
        return True

    def delete_inside(self, path: Path, anchor: Path) -> bool:
        parent = path.parent.resolve()
        if not parent.is_relative_to(anchor):
            return False
        folder = _open_folder(parent)
        try:
            os.unlink(path.name, dir_fd=folder)
        finally:
            os.close(folder)
        return True


class LinuxPlatform(PosixPlatform):
    id = "linux"

    def sdk_dirs(self) -> list[Path]:
        return [Path.home() / "Android" / "Sdk", Path("/usr/lib/android-sdk"), Path("/opt/android-sdk")]


class MacPlatform(PosixPlatform):
    id = "darwin"

    def sdk_dirs(self) -> list[Path]:
        return [Path.home() / "Library" / "Android" / "sdk"]
