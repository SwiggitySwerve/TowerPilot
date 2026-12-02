"""Reference frames: a screenshot of a screen the bot held on, so the next narrow escape is written from real frames.

Saved under ``logs/captures/<kind>/`` (git-ignored); the hourly maintenance deletes PNGs there older than 48 hours, so
nothing here deletes an existing file. Each folder from ``logs`` down is checked before anything is created inside it,
and one that is a link or junction refuses the save. The file is created exclusively (never an existing name) and,
before a byte is written, its real path is read from the open handle and must lie inside the kind folder's anchor
(taken like the maintenance pruner's): a folder swapped for a junction between the checks and the open cannot redirect
the write, and the file it made out there is deleted through the same handle. Never raises.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from towerpilot.runtime import maintenance

CAPTURE_ROOT = Path(__file__).resolve().parents[1] / "logs" / "captures"


def _real_folder(folder: Path) -> bool:
    """``folder`` exists, or is created, as a real directory (not a link or junction)."""
    if maintenance._is_link(folder):
        return False
    folder.mkdir(exist_ok=True)
    return not maintenance._is_link(folder) and folder.is_dir()


def _write_new_inside(path: Path, data: bytes, anchor: Path) -> bool:
    """Create ``path`` (never an existing one) and write ``data``, only if the created file lies inside ``anchor``."""
    if os.name != "nt":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "wb") as fh:
            if not Path(os.path.realpath(path)).is_relative_to(anchor):
                os.unlink(path)
                return False
            fh.write(data)
        return True
    import msvcrt

    k32 = maintenance._kernel32()
    generic_write, delete_access, read_attributes, create_new, normal = 0x40000000, 0x10000, 0x80, 1, 0x80
    handle = k32.CreateFileW(str(path), generic_write | delete_access | read_attributes, 0, None, create_new, normal, None)
    if handle in (None, maintenance._invalid_handle()):
        raise maintenance._win_error()
    try:
        if not maintenance._handle_inside(k32, handle, anchor):
            maintenance._delete_by_handle(k32, handle)
            return False
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY)
        handle = None  # the file object owns it now
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return True
    finally:
        if handle is not None:
            k32.CloseHandle(handle)


def save_reference_frame(frame: np.ndarray, kind: str) -> Path | None:
    """Write ``frame`` as ``logs/captures/<kind>/<timestamp>_<kind>.png``; the path, or None when it was not saved."""
    folder = CAPTURE_ROOT / kind
    try:
        for level in (CAPTURE_ROOT.parent, CAPTURE_ROOT, folder):  # logs, captures, kind: outermost first
            if not _real_folder(level):
                return None
        anchor = maintenance._anchor(folder)
        ok, png = cv2.imencode(".png", frame)
        if not ok:
            return None
        path = folder / f"{datetime.now():%Y%m%d_%H%M%S}_{kind}.png"
        return path if _write_new_inside(path, png.tobytes(), anchor) else None
    except (OSError, cv2.error):
        return None
