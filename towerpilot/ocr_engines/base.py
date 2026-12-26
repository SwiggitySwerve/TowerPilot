"""What `towerpilot.ocr` needs from a text recognizer: a command that starts a worker process.

The worker prints `TP_OCR_READY`, then answers each JSON line on stdin, `{"id": n, "images": [{"index": i, "path": p}]}`,
with `TP_OCR_BEGIN\\t<id>`, for each image `TP_OCR_IMAGE\\t<index>` and one `<y>\\t<x>\\t<text>` row per text line (top left
corner, pixels), then `TP_OCR_DONE\\t<id>`; or with `TP_OCR_ERROR\\t<id>\\t<message>`. `towerpilot.ocr` owns the process:
deadlines, restarts, health and shutdown are the same for every engine.
"""
from __future__ import annotations

import os
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path


class OcrEngine(ABC):
    id: str
    script: Path  # the worker, one self-contained file
    startup_timeout_sec = 10.0
    reading_order = False  # True when the worker already orders each visual row left to right
    image_suffix = ".png"  # how a crop is handed to the worker
    time_factor = 1.0  # callers' read budgets are set for WinRT; a slower engine gets this many times as long

    # The script as this process loaded it. Every worker (and every respawn after a failure) runs a copy of these bytes,
    # so a merge that changes the script on disk cannot hand a running process one that speaks another protocol (live
    # 2026-12-03: an old reader rejected a new script's TP_OCR_READY line on every call for 13 h).
    source: bytes

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls.source = cls.script.read_bytes()

    def __init__(self) -> None:
        self._copy: str | None = None

    @abstractmethod
    def available(self) -> bool:
        """Whether this machine can run it."""

    @abstractmethod
    def arguments(self, script: str) -> list[str]:
        """The command line that runs the worker `script`."""

    def crop_scale(self, requested: float) -> float:
        """How much to enlarge a crop before reading it, given what the caller asks for."""
        return requested

    def command(self) -> list[str]:
        """The worker's command line, on this process's private copy of its script. Callers serialize this with
        `release()`."""
        if self._copy is None or not os.path.exists(self._copy):
            fd, path = tempfile.mkstemp(prefix=f"tp_{self.id}_{os.getpid()}_", suffix=self.script.suffix)
            with os.fdopen(fd, "wb") as fh:
                fh.write(self.source)
            self._copy = path
        return self.arguments(self._copy)

    def release(self) -> None:
        """Remove the private copy."""
        if self._copy is not None:
            try:
                os.remove(self._copy)
            except OSError:
                pass
            self._copy = None
