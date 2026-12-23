"""Emulator hooks. The core talks plain ADB; what one emulator does differently lives in its `Emulator` class here.

To support another emulator, subclass `Emulator` and add an instance to `EMULATORS`. One that behaves like stock Android
needs no class at all: put its serial in `adb.serial`. `python -m towerpilot.emulators` lists and checks devices.
"""
from __future__ import annotations

from pathlib import Path

from towerpilot.emulators.android_sdk import AndroidEmulator
from towerpilot.emulators.base import CaptureError, Emulator, PreviewStream, PreviewUnavailable, Shell
from towerpilot.emulators.bluestacks import BlueStacks
from towerpilot.emulators.ldplayer import LDPlayer
from towerpilot.emulators.mumu import MuMu
from towerpilot.emulators.waydroid import Waydroid

__all__ = [
    "EMULATORS", "CaptureError", "Emulator", "PreviewStream", "PreviewUnavailable", "adb_candidates", "for_platform",
    "open_preview", "preview_backends", "resolve_display",
]

EMULATORS: tuple[Emulator, ...] = (MuMu(), AndroidEmulator(), BlueStacks(), LDPlayer(), Waydroid())


def for_platform(platform_id: str) -> list[Emulator]:
    return [emulator for emulator in EMULATORS if platform_id in emulator.platforms]


def preview_backends() -> tuple[str, ...]:
    """The `stream.backend` values that name one emulator's native preview."""
    return tuple(emulator.id for emulator in EMULATORS if emulator.has_preview)


def adb_candidates(platform_id: str, *, install_dir: str = "", adb_exe: str = "") -> list[Path]:
    return [
        path
        for emulator in for_platform(platform_id)
        for path in emulator.adb_candidates(install_dir=install_dir, adb_exe=adb_exe)
    ]


def resolve_display(shell: Shell) -> tuple[str | None, int | None]:
    """The first emulator that finds the game on a secondary display decides; none means the default display."""
    for emulator in EMULATORS:
        physical, logical = emulator.resolve_display(shell)
        if physical is not None:
            return physical, logical
    return None, None


def open_preview(
    backend: str, serial: str, *, adb_exe: str = "", install_dir: str = "", index: int = -1, package: str = ""
) -> PreviewStream:
    """The native preview of `backend` (an emulator id), or with "auto" of the first emulator that has this device."""
    error = PreviewUnavailable("No emulator with a native preview")
    for emulator in EMULATORS:
        if not emulator.has_preview or backend not in ("auto", emulator.id):
            continue
        try:
            return emulator.open_preview(
                serial, adb_exe=adb_exe, install_dir=install_dir, index=index, package=package
            )
        except PreviewUnavailable as exc:
            error = exc
    raise error
