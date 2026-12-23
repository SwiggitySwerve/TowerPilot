"""LDPlayer 14 on Windows. LDPlayer 9 runs Android 9, which cannot install the game."""
from __future__ import annotations

from pathlib import Path

from towerpilot.emulators.base import Emulator


class LDPlayer(Emulator):
    """Its instances sit on the Android emulator ports, so adb lists them by itself (`emulator-5554`, `-5556`, ...)."""

    id = "ldplayer"
    label = "LDPlayer"
    platforms = ("win32",)

    def adb_candidates(self, *, install_dir: str = "", adb_exe: str = "") -> list[Path]:
        return [Path(r"C:\LDPlayer\LDPlayer14\adb.exe")]
