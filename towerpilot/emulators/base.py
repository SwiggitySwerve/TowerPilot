"""What Tower Pilot can ask of one kind of Android emulator. Every hook has a default that suits plain Android over ADB,
so an emulator only overrides what it does differently."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import numpy as np

Shell = Callable[[str], str]  # runs one command on the device and returns its text


class CaptureError(RuntimeError):
    """Raised when a frame cannot be captured from the emulator."""


class PreviewUnavailable(CaptureError):
    """This emulator has no native preview for the configured device."""


class PreviewStream(Protocol):
    """A fast picture source for the dashboard and idle scans. Never used to verify a tap (CLAUDE.md rule 4)."""

    backend: str  # the id shown as the stream's backend

    def read(self, timeout: float = 2.0) -> np.ndarray: ...

    def close(self) -> None: ...


class Emulator:
    id: str
    label: str
    platforms: tuple[str, ...] = ("win32", "linux", "darwin")  # sys.platform values it runs on
    has_preview = False  # True: `open_preview` works, and its id is a valid `stream.backend`

    def adb_candidates(self, *, install_dir: str = "", adb_exe: str = "") -> list[Path]:
        """Paths of the adb program the emulator ships. They need not exist."""
        return []

    def serials(self, *, install_dir: str = "") -> list[str]:
        """TCP addresses its running or configured devices answer on. Leave out devices adb lists by itself."""
        return []

    def owns(self, props: dict[str, str]) -> bool:
        """Whether these `getprop` values are this emulator's."""
        return False

    def resolve_display(self, shell: Shell) -> tuple[str | None, int | None]:
        """(physical id for `screencap -d`, logical id for `input -d`) of a secondary display that shows the game, or
        (None, None) for the default display. (id, None) means unpaired: captures and taps are refused."""
        return None, None

    def open_preview(self, serial: str, *, adb_exe: str, install_dir: str, index: int, package: str) -> PreviewStream:
        raise PreviewUnavailable(f"{self.label} has no native preview")
