"""What Tower Pilot needs from an operating system."""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, TextIO


class Platform(ABC):
    id: str
    adb_name: str  # the adb program's file name

    @abstractmethod
    def hidden_process_kwargs(self, *, responsive: bool = False) -> dict[str, Any]:
        """`subprocess` arguments for a helper with no window; `responsive` asks for a raised priority where allowed."""

    @abstractmethod
    def detached_process_kwargs(self) -> dict[str, Any]:
        """`subprocess` arguments for a process that outlives this one."""

    @abstractmethod
    def try_lock(self, handle: TextIO) -> bool:
        """Take an exclusive lock on an open file, held until the process exits. False: another process holds it."""

    @abstractmethod
    def sdk_dirs(self) -> list[Path]:
        """Where the Android SDK is installed by default."""

    @abstractmethod
    def write_new_inside(self, path: Path, data: bytes, anchor: Path) -> bool:
        """Create `path` (never an existing file) and write `data`, only if the file really lies inside `anchor`. A
        folder on the way swapped for a link must not move it out."""

    @abstractmethod
    def delete_inside(self, path: Path, anchor: Path) -> bool:
        """Delete `path` only if it really lies inside `anchor`, safe against the same swap."""

    def alert(self, title: str, message: str) -> None:
        """Show a blocking message to the person. The message is already on stderr and in the log."""
