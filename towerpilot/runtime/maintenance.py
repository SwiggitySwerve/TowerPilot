"""Runtime maintenance: delete screen captures older than 48 hours, at tray start and then every hour.

Covers every PNG under ``logs/captures/`` (the tournament reference frames and anything saved beside them) and the
``tp_ocr_*.png`` crops `ocr.read_texts` leaves in the temp folder when a read is killed mid-way. Nothing else is touched.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

CAPTURE_MAX_AGE_SEC = 48 * 3600.0
CLEANUP_INTERVAL_SEC = 3600.0


def prune_old_captures(
    captures_dir: Path,
    *,
    temp_dir: Path | None = None,
    now: float | None = None,
    max_age_sec: float = CAPTURE_MAX_AGE_SEC,
) -> int:
    """Delete capture PNGs (and stale OCR temp crops) last written more than ``max_age_sec`` ago; returns how many.

    Never leaves the capture folder: a symlink or junction (the folder itself or anything inside it) is not followed."""
    cutoff = (time.time() if now is None else now) - max_age_sec
    root = Path(captures_dir)
    deleted = 0
    try:
        anchor = _anchor(root)
        deleted += sum(_delete_if_old(path, cutoff, anchor) for path in _own_pngs(root))
    except OSError:
        pass
    try:
        temp = Path(tempfile.gettempdir()) if temp_dir is None else temp_dir
        if temp.is_dir():
            temp_anchor = _anchor(temp)
            deleted += sum(_delete_if_old(path, cutoff, temp_anchor) for path in temp.glob("tp_ocr_*.png"))
    except OSError:
        pass  # no usable temp folder: the captures are done either way
    return deleted


def _anchor(folder: Path) -> Path:
    """The folder's real parent plus its own name as spelled on disk, never the folder resolved: if the folder is (or
    becomes) a link, its files' real paths fall outside the anchor and nothing is deleted."""
    folder = Path(folder).absolute()
    if not folder.name:  # a drive root has no parent entry to name it
        return folder.resolve()
    parent = folder.parent.resolve()
    own = os.lstat(folder)  # the folder's own entry, not followed if it is a link
    for entry in os.scandir(parent):  # the same entry as listed, under its on-disk spelling
        try:
            if os.path.samestat(os.lstat(entry.path), own):
                return parent / entry.name
        except OSError:
            continue  # an unreadable sibling is not the folder
    raise FileNotFoundError(folder)  # swapped while being named: skip this pass


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _own_pngs(root: Path) -> list[Path]:
    """PNGs under ``root``, walking real folders only. An entry that cannot be read is skipped, not the whole pass."""
    try:
        if _is_link(root) or not root.is_dir():
            return []
    except OSError:
        return []
    found: list[Path] = []
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if _is_link(entry):
                    continue
                if entry.is_dir():
                    pending.append(entry)
                elif entry.suffix.lower() == ".png":
                    found.append(entry)
            except OSError:
                continue
    return found


def _delete_if_old(path: Path, cutoff: float, anchor: Path) -> int:
    """Delete ``path`` if it is old, and only if it lies inside ``anchor``, the folder's real path taken before the
    walk (a folder on its way, or the folder itself, may have been swapped for a link since)."""
    try:
        if not _is_link(path) and path.is_file() and path.stat().st_mtime < cutoff:
            return int(_delete_inside(path, anchor))
    except OSError:
        pass  # in use or already gone: the next pass tries again
    return 0


def _delete_inside(path: Path, anchor: Path) -> bool:
    """Delete ``path`` if its real location is inside ``anchor``. On Windows the check and the delete use one open
    handle, so a folder swapped for a link in between cannot redirect the delete."""
    if os.name != "nt":
        if not path.resolve().is_relative_to(anchor):
            return False
        path.unlink()
        return True
    k32 = _kernel32()
    # No FILE_SHARE_DELETE: while the handle is open nobody else can move or delete the file
    delete_access, read_attributes, share_read_write, open_existing, open_reparse_point = 0x10000, 0x80, 0x3, 3, 0x200000
    handle = k32.CreateFileW(str(path), delete_access | read_attributes, share_read_write, None, open_existing,
                             open_reparse_point, None)
    if handle in (None, _invalid_handle()):
        raise _win_error()
    try:
        if not _handle_inside(k32, handle, anchor):
            return False
        _delete_by_handle(k32, handle)
        return True
    finally:
        k32.CloseHandle(handle)


def _invalid_handle() -> int:
    from ctypes import wintypes

    return wintypes.HANDLE(-1).value


def _win_error() -> OSError:
    import ctypes

    return ctypes.WinError(ctypes.get_last_error())


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


def _handle_inside(k32, handle, anchor: Path) -> bool:
    """The open file's real path (read from its handle, so no later swap can change it) lies inside ``anchor``."""
    import ctypes

    buf = ctypes.create_unicode_buffer(32768)
    if not k32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0):
        raise _win_error()
    real = buf.value
    real = "\\\\" + real[8:] if real.startswith("\\\\?\\UNC\\") else real.removeprefix("\\\\?\\")
    # Exact case: both paths are the filesystem's own names, and a case-sensitive folder may hold "Captures" too
    return str(_handle_path_hook(Path(real))).startswith(str(anchor).rstrip("\\") + "\\")


def _delete_by_handle(k32, handle) -> None:
    import ctypes

    delete = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
    if not k32.SetFileInformationByHandle(handle, 4, ctypes.byref(delete), 1):  # 4 = FileDispositionInfo
        raise _win_error()


def _handle_path_hook(real: Path) -> Path:
    """The open file's real path; a seam for the swap-after-open test."""
    return real


def start_capture_cleanup(
    captures_dir: Path,
    stop_event: threading.Event,
    *,
    log: Callable[..., object] | None = None,
    interval_sec: float = CLEANUP_INTERVAL_SEC,
    prune: Callable[..., int] = prune_old_captures,
) -> threading.Thread:
    """Run ``prune`` now and then every ``interval_sec`` on a daemon thread until ``stop_event`` is set."""

    def loop() -> None:
        while True:
            try:
                deleted = prune(captures_dir)
            except Exception as exc:  # noqa: BLE001 - maintenance must never take the tray down
                if log is not None:
                    log(f"Capture cleanup failed: {exc}", event="captures_prune_error", error=str(exc))
            else:
                if deleted and log is not None:
                    log(f"Deleted {deleted} screen captures older than 48 h", event="captures_pruned", deleted=deleted)
            if stop_event.wait(interval_sec):
                return

    thread = threading.Thread(target=loop, name="capture-cleanup", daemon=True)
    thread.start()
    return thread
