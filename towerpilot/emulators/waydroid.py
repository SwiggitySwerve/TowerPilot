"""Waydroid on Linux: Android in a container, on the desktop's Wayland session."""
from __future__ import annotations

from towerpilot.emulators.base import Emulator


class Waydroid(Emulator):
    """adb has to be allowed inside Android first. The address is Waydroid's default; `waydroid status` prints it."""

    id = "waydroid"
    label = "Waydroid"
    platforms = ("linux",)

    def serials(self, *, install_dir: str = "") -> list[str]:
        return ["192.168.240.112:5555"]

    def owns(self, props: dict[str, str]) -> bool:
        return "waydroid" in " ".join(props.values()).lower()
