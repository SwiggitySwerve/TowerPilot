"""Operating-system hooks. The rest of Tower Pilot calls `current()` and never checks which OS it runs on.

To support another OS, subclass `Platform` (or `PosixPlatform`) and add it to `PLATFORMS`.
"""
from __future__ import annotations

import sys
from functools import lru_cache

from towerpilot.platforms.base import Platform
from towerpilot.platforms.posix import LinuxPlatform, MacPlatform
from towerpilot.platforms.windows import WindowsPlatform

PLATFORMS: dict[str, type[Platform]] = {
    "win32": WindowsPlatform,
    "linux": LinuxPlatform,
    "darwin": MacPlatform,
}


@lru_cache(maxsize=1)
def current() -> Platform:
    """This machine's hooks. An OS without its own entry (a BSD) gets the POSIX ones."""
    return PLATFORMS.get(sys.platform, LinuxPlatform)()
