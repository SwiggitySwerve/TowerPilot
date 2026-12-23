"""Windows' built-in text recognition, through hidden Windows PowerShell 5.1. Nothing to install."""
from __future__ import annotations

import sys
from pathlib import Path

from towerpilot.ocr_engines.base import OcrEngine


class WinRtEngine(OcrEngine):
    id = "winrt"
    script = Path(__file__).with_name("winocr.ps1")

    def available(self) -> bool:
        return sys.platform == "win32"

    def arguments(self, script: str) -> list[str]:
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, "-Serve"]
