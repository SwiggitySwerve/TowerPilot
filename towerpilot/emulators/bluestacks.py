"""BlueStacks 5 on Windows. The game needs an Android 13 instance: Android 11 and older cannot install it."""
from __future__ import annotations

import os
import re
from pathlib import Path

from towerpilot.emulators.base import Emulator

_PORT_RE = re.compile(r'^bst\.instance\.[^.\s]+\.status\.adb_port="?(\d+)"?\s*$', re.MULTILINE)


class BlueStacks(Emulator):
    """Each instance writes its ADB port to bluestacks.conf when it starts, and the port can change between starts."""

    id = "bluestacks"
    label = "BlueStacks"
    platforms = ("win32",)

    def adb_candidates(self, *, install_dir: str = "", adb_exe: str = "") -> list[Path]:
        return [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "BlueStacks_nxt" / "HD-Adb.exe"]

    def config_file(self) -> Path:
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "BlueStacks_nxt" / "bluestacks.conf"

    def serials(self, *, install_dir: str = "") -> list[str]:
        try:
            text = self.config_file().read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return [f"127.0.0.1:{port}" for port in dict.fromkeys(_PORT_RE.findall(text))]
