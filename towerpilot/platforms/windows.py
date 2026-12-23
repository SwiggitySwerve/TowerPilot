"""Windows hooks. Files are created and deleted through one open handle, whose real path is checked first."""
from __future__ import annotations

import errno
import os
import subprocess
import traceback
from pathlib import Path
from typing import Any, TextIO

from towerpilot.platforms.base import Platform

_DELETE, _GENERIC_WRITE, _READ_ATTRIBUTES = 0x10000, 0x40000000, 0x80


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


class WindowsPlatform(Platform):
    id = "win32"
    adb_name = "adb.exe"

    def hidden_process_kwargs(self, *, responsive: bool = False) -> dict[str, Any]:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if responsive:
            flags |= getattr(subprocess, "ABOVE_NORMAL_PRIORITY_CLASS", 0)
        return {"creationflags": flags}

    def detached_process_kwargs(self) -> dict[str, Any]:
        return {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        }

    def try_lock(self, handle: TextIO) -> bool:
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno == errno.EACCES:
                return False
            raise
        return True

    def sdk_dirs(self) -> list[Path]:
        local = os.environ.get("LOCALAPPDATA")
        return [Path(local) / "Android" / "Sdk"] if local else []

    def write_new_inside(self, path: Path, data: bytes, anchor: Path) -> bool:
        import msvcrt

        k32 = _kernel32()
        create_new, normal = 1, 0x80
        handle = k32.CreateFileW(
            str(path), _GENERIC_WRITE | _DELETE | _READ_ATTRIBUTES, 0, None, create_new, normal, None
        )
        if handle in (None, _invalid_handle()):
            raise _win_error()
        try:
            if not _handle_inside(k32, handle, anchor):
                _delete_by_handle(k32, handle)
                return False
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY)
            handle = None  # the file object owns it now
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            return True
        finally:
            if handle is not None:
                k32.CloseHandle(handle)

    def delete_inside(self, path: Path, anchor: Path) -> bool:
        k32 = _kernel32()
        # No FILE_SHARE_DELETE: while the handle is open nobody else can move or delete the file
        share_read_write, open_existing, open_reparse_point = 0x3, 3, 0x200000
        handle = k32.CreateFileW(str(path), _DELETE | _READ_ATTRIBUTES, share_read_write, None, open_existing,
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

    def alert(self, title: str, message: str) -> None:
        import ctypes

        try:
            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
        except OSError:
            traceback.print_exc()
